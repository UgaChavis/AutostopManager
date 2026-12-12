from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing, contextmanager
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from mcp.types import LATEST_PROTOCOL_VERSION, CallToolResult

from autostop_manager import crm_parts_store
from autostop_manager.config import CrmMcpConnectionConfig
from autostop_manager.crm_parts_store import PARTS_STORE_COLUMN, parts_store_cards


class FakeCrmGateway:
    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {
            "other-1": {
                "id": "other-1",
                "column": "inbox",
                "title": "Other",
                "vehicle": "",
                "description": "Unrelated",
                "updated_at": "r1",
            },
        }
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def invoke(self, name: str, arguments: dict[str, Any], *, idempotency_key: str = "") -> dict[str, Any]:
        self.calls.append((name, arguments, idempotency_key))
        if name == "search_cards":
            cards = [card for card in self.cards.values() if card["column"] == arguments["column"]]
            return {"ok": True, "data": {"data": {"cards": cards, "meta": {"has_more": False}}}}
        if name == "get_card":
            card = self.cards.get(arguments["card_id"])
            return {"ok": bool(card), "data": {"data": {"card": dict(card)}} if card else {}}
        if name == "create_card":
            card = {"id": "store-1", **arguments, "updated_at": "r1"}
            self.cards["store-1"] = card
            return {"ok": True, "data": {"data": {"card": dict(card)}}}
        if name == "update_card":
            card = self.cards[arguments["card_id"]]
            if card["updated_at"] != arguments["expected_updated_at"]:
                return {"ok": False}
            card.update(description=arguments["description"], updated_at="r2")
            return {"ok": True, "data": {"data": {"card": dict(card)}}}
        raise AssertionError(name)


def test_parts_store_keeps_explicit_sync_transport_in_the_callers_thread():
    with closing(sqlite3.connect(":memory:")) as connection:

        class ThreadBoundGateway(FakeCrmGateway):
            def invoke(self, name, arguments, *, idempotency_key=""):
                assert connection.execute("SELECT 1").fetchone() == (1,)
                return super().invoke(name, arguments, idempotency_key=idempotency_key)

        async def create():
            return parts_store_cards(
                "create", transport=ThreadBoundGateway(), title="Synthetic", idempotency_key="same-thread"
            )

        result = asyncio.run(create())

    assert result["status"] == "completed"


def test_parts_store_card_create_list_append_and_other_column_is_rejected():
    gateway = FakeCrmGateway()
    created = parts_store_cards(
        "create",
        transport=gateway,
        title="Synthetic part inquiry",
        description="Initial facts",
        idempotency_key="create-synthetic-1",
    )
    assert created["ok"] is True
    assert created["card"]["column"] == PARTS_STORE_COLUMN
    assert gateway.calls[0] == (
        "create_card",
        {
            "title": "Synthetic part inquiry",
            "vehicle": "",
            "description": "Initial facts",
            "column": PARTS_STORE_COLUMN,
        },
        "create-synthetic-1",
    )

    listed = parts_store_cards("list", transport=gateway)
    assert [card["id"] for card in listed["items"]] == ["store-1"]
    assert gateway.calls[-1][1]["column"] == PARTS_STORE_COLUMN

    appended = parts_store_cards(
        "append_note",
        transport=gateway,
        card_id="store-1",
        note="Next step",
        expected_updated_at="r1",
        idempotency_key="append-synthetic-1",
    )
    assert appended["ok"] is True
    assert appended["card"]["description"] == "Initial facts\n\nNext step"
    assert gateway.calls[-2] == (
        "update_card",
        {"card_id": "store-1", "description": "Initial facts\n\nNext step", "expected_updated_at": "r1"},
        "append-synthetic-1",
    )
    writes_before = len([name for name, _, _ in gateway.calls if name == "update_card"])
    assert (
        parts_store_cards(
            "append_note",
            transport=gateway,
            card_id="store-1",
            note="Again",
            expected_updated_at="r1",
            idempotency_key="append-synthetic-2",
        )["error"]
        == "card_revision_changed"
    )
    assert (
        parts_store_cards(
            "append_note",
            transport=gateway,
            card_id="other-1",
            note="Do not write",
            idempotency_key="append-synthetic-3",
        )["error"]
        == "card_outside_parts_store"
    )
    assert len([name for name, _, _ in gateway.calls if name == "update_card"]) == writes_before


@pytest.fixture
def loopback_gateway(monkeypatch):
    crm_parts_store._read_schemas.cache_clear()
    calls: list[tuple[str, dict[str, Any]]] = []
    raw_replies: list[SimpleNamespace | CallToolResult | Exception] = []
    sessions: list[object] = []

    class FakeHttpClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    @asynccontextmanager
    async def fake_stream(_url, *, http_client):
        yield object(), object(), lambda: None

    class FakeSession:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def initialize(self):
            sessions.append(self)

        async def call_tool(self, name, arguments, **_kwargs):
            calls.append((name, arguments))
            if name == "get_raw_capability_schema":
                capability = arguments["name"]
                return SimpleNamespace(
                    isError=False,
                    structuredContent={
                        "ok": True,
                        "summary": {
                            "name": capability,
                            "risk": "write" if capability in {"create_card", "update_card"} else "read",
                            "schema_hash": "a" * 16,
                        },
                        "data": {"input_schema": {"type": "object"}},
                    },
                )
            reply = raw_replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr(crm_parts_store.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(crm_parts_store, "streamable_http_client", fake_stream)
    monkeypatch.setattr(crm_parts_store, "ClientSession", FakeSession)
    transport = crm_parts_store.LoopbackCrmPartsStoreTransport(
        CrmMcpConnectionConfig(
            configured=True,
            url="http://127.0.0.1:8001/mcp",
            bearer_token="synthetic-token",
        )
    )
    return transport, calls, raw_replies, sessions


def test_loopback_transport_uses_live_schema_and_preserves_full_get_card_shape(loopback_gateway):
    transport, calls, raw_replies, _ = loopback_gateway
    reply = SimpleNamespace(
        isError=False,
        structuredContent={
            "ok": True,
            "data": {
                "ok": True,
                "data": {
                    "card": {
                        "id": "store-1",
                        "column": PARTS_STORE_COLUMN,
                        "title": "Synthetic",
                        "vehicle": "",
                        "description": "A" * 5000,
                        "updated_at": "r1",
                    }
                },
            },
        },
    )
    raw_replies.extend((reply, reply))
    read = transport.invoke("get_card", {"card_id": "store-1"})
    assert crm_parts_store._card(read)["description"] == "A" * 5000
    assert calls[1][1]["allow_large_output"] is True
    transport.invoke(
        "create_card", {"title": "Synthetic", "column": PARTS_STORE_COLUMN}, idempotency_key="synthetic-create-1"
    )
    assert calls[3][1]["idempotency_key"] == "synthetic-create-1"
    assert calls[3][1]["arguments"]["column"] == PARTS_STORE_COLUMN


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_append_uses_one_session_and_independently_reads_the_written_card(monkeypatch, loopback_gateway, cleanup_fails):
    transport, calls, raw_replies, sessions = loopback_gateway
    monkeypatch.setattr(crm_parts_store, "LoopbackCrmPartsStoreTransport", lambda _config: transport)
    if cleanup_fails:
        original_stream = crm_parts_store.streamable_http_client

        @asynccontextmanager
        async def failing_stream(*args, **kwargs):
            async with original_stream(*args, **kwargs) as streams:
                yield streams
                raise OSError("Synthetic cleanup failure")

        monkeypatch.setattr(crm_parts_store, "streamable_http_client", failing_stream)
    original = {"id": "store-1", "column": PARTS_STORE_COLUMN, "description": "Original", "updated_at": "r1"}
    updated = {**original, "description": "Original\n\nNew note", "updated_at": "r2"}
    for card in (original, updated, updated):
        raw_replies.append(
            SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {"data": {"card": card}}})
        )

    result = parts_store_cards("append_note", card_id="store-1", note="New note", idempotency_key="append-synthetic")

    assert result["ok"] is True
    assert len(sessions) == 1
    assert [(tool, args["name"]) for tool, args in calls] == [
        ("get_raw_capability_schema", "get_card"),
        ("call_raw_capability", "get_card"),
        ("get_raw_capability_schema", "update_card"),
        ("call_raw_capability", "update_card"),
        ("call_raw_capability", "get_card"),
    ]
    assert calls[3][1]["arguments"]["expected_updated_at"] == "r1"
    assert calls[3][1]["idempotency_key"] == "append-synthetic"


def test_crm_session_initialization_has_its_own_deadline(monkeypatch, loopback_gateway):
    transport, calls, _, _ = loopback_gateway
    monkeypatch.setattr(crm_parts_store, "_TIMEOUT_SECONDS", 0.05)

    async def stalled_initialize(_session):
        await asyncio.sleep(0.5)

    monkeypatch.setattr(crm_parts_store.ClientSession, "initialize", stalled_initialize)

    result = transport.invoke("create_card", {"title": "Synthetic"}, idempotency_key="synthetic-key")

    assert result["error"] == "crm_mcp_transport_failed"
    assert result["status"] == "blocked"
    assert calls == []


def test_crm_deadline_also_bounds_streamable_http_session_cleanup(monkeypatch):
    calls = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            await asyncio.sleep(5)
            return httpx.Response(204)

        message = json.loads(request.content)
        method = message["method"]
        calls.append(method)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            await asyncio.sleep(5)
            return httpx.Response(503)
        assert method == "initialize"
        return httpx.Response(
            200,
            headers={"mcp-session-id": "synthetic-session"},
            json={
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "serverInfo": {"name": "synthetic", "version": "1"},
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(crm_parts_store.httpx, "AsyncClient", lambda **_kwargs: client)
    monkeypatch.setattr(crm_parts_store, "_OPERATION_TIMEOUT_SECONDS", 0.2)
    transport = crm_parts_store.LoopbackCrmPartsStoreTransport(
        CrmMcpConnectionConfig(configured=True, url="http://crm.invalid/mcp", bearer_token="synthetic")
    )

    result = asyncio.run(
        asyncio.wait_for(transport._run_async(lambda call: call("get_card", {"card_id": "synthetic"})), 1)
    )
    assert result["error"] == "crm_mcp_transport_failed"
    assert result["outcome_uncertain"] is False
    assert calls == ["initialize", "notifications/initialized", "tools/call"]


@pytest.mark.parametrize("stalled_capability", ["get_card", "update_card"])
def test_crm_operation_deadline_preserves_write_dispatch_state(monkeypatch, loopback_gateway, stalled_capability):
    transport, calls, raw_replies, _ = loopback_gateway
    monkeypatch.setattr(crm_parts_store, "LoopbackCrmPartsStoreTransport", lambda _config: transport)
    original_fail_after = anyio.fail_after
    original_call_tool = crm_parts_store.ClientSession.call_tool
    operation_scope: anyio.CancelScope | None = None
    original = {"id": "store-1", "column": PARTS_STORE_COLUMN, "description": "Original", "updated_at": "r1"}
    raw_replies.append(
        SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {"data": {"card": original}}})
    )

    @contextmanager
    def capture_operation_scope(delay, *, shield=False):
        nonlocal operation_scope
        with original_fail_after(delay, shield=shield) as scope:
            if delay == crm_parts_store._OPERATION_TIMEOUT_SECONDS:
                operation_scope = scope
            yield scope

    async def call_tool(session, name, arguments, **kwargs):
        if name == "call_raw_capability" and arguments["name"] == stalled_capability:
            calls.append((name, arguments))
            # Expire the real deadline at dispatch regardless of setup time.
            assert operation_scope is not None
            operation_scope.deadline = anyio.current_time() - 1
            await anyio.lowlevel.checkpoint()
            pytest.fail("CRM operation did not time out")
        return await original_call_tool(session, name, arguments, **kwargs)

    monkeypatch.setattr(anyio, "fail_after", capture_operation_scope)
    monkeypatch.setattr(crm_parts_store.ClientSession, "call_tool", call_tool)

    result = parts_store_cards("append_note", card_id="store-1", note="New note", idempotency_key="append-synthetic")

    write_attempted = stalled_capability == "update_card"
    expected_calls = ["get_card", "update_card"] if write_attempted else ["get_card"]
    assert operation_scope is not None and operation_scope.cancelled_caught
    assert result["error"] == "crm_mcp_transport_failed"
    assert result["outcome_uncertain"] is write_attempted
    assert [args["name"] for tool, args in calls if tool == "call_raw_capability"] == expected_calls


def _card_lookup_error(code, *, card_id="store-1", name="get_card"):
    return SimpleNamespace(
        isError=True,
        structuredContent={
            "ok": False,
            "status": "failed",
            "summary": {"name": name, "risk": "read"},
            "data": {"ok": False, "data": None, "error": {"code": code, "details": {"card_id": card_id}}},
            "warnings": ["raw_capability_failed"],
        },
    )


@pytest.mark.parametrize("operation", ["get", "append_note"])
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        pytest.param(_card_lookup_error("not_found"), "card_not_found", id="confirmed-absence"),
        pytest.param(_card_lookup_error("not_found", card_id="store-other"), "crm_get_failed", id="wrong-card"),
        pytest.param(_card_lookup_error("not_found", name="search_cards"), "crm_get_failed", id="wrong-capability"),
        pytest.param(_card_lookup_error("board_api_unreachable"), "crm_get_failed", id="upstream-unreachable"),
        pytest.param(OSError("Synthetic transport failure"), "crm_get_failed", id="transport-failure"),
        pytest.param(
            SimpleNamespace(isError=True, structuredContent={"ok": False, "status": "blocked"}),
            "crm_get_failed",
            id="gateway-blocked",
        ),
        pytest.param(
            SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {"data": {}}}),
            "crm_get_invalid",
            id="malformed-success",
        ),
    ],
)
def test_parts_store_exact_lookup_distinguishes_absence_and_unavailable_data(
    loopback_gateway, operation, reply, expected
):
    transport, calls, raw_replies, _ = loopback_gateway
    raw_replies.append(reply)

    result = parts_store_cards(
        operation,
        transport=transport,
        card_id="store-1",
        note="Synthetic next step",
        expected_updated_at="r1",
        idempotency_key="synthetic-note-1",
    )

    assert result == {
        "ok": False,
        "status": "blocked",
        "error": expected,
        "column": "parts_store",
        "outcome_uncertain": False,
    }
    assert [(tool, arguments["name"]) for tool, arguments in calls] == [
        ("get_raw_capability_schema", "get_card"),
        ("call_raw_capability", "get_card"),
    ]


def test_parts_store_create_exposes_only_safe_gateway_failure_code():
    class BlockedGateway:
        def invoke(self, _name, _arguments, *, idempotency_key=""):
            return {"ok": False, "status": "blocked", "warnings": ["agent_gateway_writes_disabled"]}

    result = parts_store_cards(
        "create", transport=BlockedGateway(), title="Synthetic", idempotency_key="create-synthetic-2"
    )
    assert result["ok"] is False
    assert result["gateway_warning"] == "agent_gateway_writes_disabled"
    assert result["outcome_uncertain"] is False


@pytest.mark.parametrize(("operation", "capability"), [("create", "create_card"), ("append_note", "update_card")])
@pytest.mark.parametrize(
    ("warning", "status", "binding", "uncertain"),
    [
        ("agent_gateway_writes_disabled", "blocked", "none", False),
        ("maintenance_mode_raw_write_blocked", "blocked", "none", False),
        ("schema_hash_mismatch_rediscover_capability", "blocked", "exact", False),
        ("schema_hash_mismatch_rediscover_capability", "blocked", "wrong", True),
        ("verification_failed_compensation_required", "compensating", "exact", True),
        ("agent_gateway_writes_disabled", "blocked", "dispatched", True),
        ("unknown_failure", "blocked", "none", True),
    ],
)
def test_parts_store_wire_write_refusal_is_known_only_before_dispatch(
    monkeypatch, loopback_gateway, operation, capability, warning, status, binding, uncertain
):
    transport, calls, raw_replies, _ = loopback_gateway
    monkeypatch.setattr(crm_parts_store, "LoopbackCrmPartsStoreTransport", lambda _config: transport)
    if operation == "append_note":
        card = {"id": "store-1", "column": PARTS_STORE_COLUMN, "description": "Original", "updated_at": "r1"}
        raw_replies.append(CallToolResult(content=[], structuredContent={"ok": True, "data": {"data": {"card": card}}}))
    summary = {} if binding == "none" else {"name": capability, "current_schema_hash": "b" * 16}
    if binding == "wrong":
        summary["name"] = "get_card"
    raw_replies.append(
        CallToolResult(
            isError=True,
            content=[],
            structuredContent={
                "ok": False,
                "format": "agent_envelope_v2",
                "status": status,
                "run_id": 1 if binding == "dispatched" or status == "compensating" else None,
                "summary": summary,
                "data": None,
                "verification": {},
                "warnings": [warning],
            },
        )
    )

    result = parts_store_cards(
        operation, title="Synthetic", card_id="store-1", note="New note", idempotency_key="write-synthetic"
    )

    assert result["ok"] is False
    assert result["status"] == ("uncertain" if uncertain else "blocked")
    assert result["outcome_uncertain"] is uncertain
    assert result.get("gateway_warning") == (None if uncertain else warning)
    writes = [args for tool, args in calls if tool == "call_raw_capability" and args.get("idempotency_key")]
    assert [(write["name"], write["idempotency_key"]) for write in writes] == [(capability, "write-synthetic")]


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_parts_store_verifies_crm_line_endings_and_deduplicates_without_changing_write_body(newline):
    class NormalizingCrmGateway(FakeCrmGateway):
        def invoke(self, name, arguments, *, idempotency_key=""):
            result = super().invoke(name, arguments, idempotency_key=idempotency_key)
            if name in {"create_card", "update_card"}:
                description = arguments["description"].replace("\r\n", "\n").replace("\r", "\n")
                self.cards["store-1"]["description"] = description
                result["data"]["data"]["card"]["description"] = description
            return result

    gateway = NormalizingCrmGateway()
    description = f"Original{newline}two lines"
    note = f"New note{newline}two lines"
    created = parts_store_cards(
        "create", transport=gateway, title="Synthetic", description=description, idempotency_key="create-synthetic"
    )
    appended = parts_store_cards(
        "append_note", transport=gateway, card_id="store-1", note=note, idempotency_key="append-synthetic"
    )
    repeated = parts_store_cards(
        "append_note", transport=gateway, card_id="store-1", note=note, idempotency_key="new-append-synthetic"
    )

    assert created["status"] == appended["status"] == "completed"
    assert repeated["status"] == "already_present"
    assert repeated["card"]["description"] == "Original\ntwo lines\n\nNew note\ntwo lines"
    assert [
        (args["description"], key) for name, args, key in gateway.calls if name in {"create_card", "update_card"}
    ] == [
        (description, "create-synthetic"),
        (f"Original\ntwo lines\n\n{note}", "append-synthetic"),
    ]


def test_parts_store_note_suffix_is_not_a_complete_history_block():
    gateway = FakeCrmGateway()
    parts_store_cards(
        "create",
        transport=gateway,
        title="Synthetic",
        description="Предложение не отправлено",
        idempotency_key="create-synthetic-suffix",
    )

    result = parts_store_cards(
        "append_note",
        transport=gateway,
        card_id="store-1",
        note="отправлено",
        idempotency_key="append-synthetic-suffix",
    )

    assert result["status"] == "completed"
    assert result["card"]["description"] == "Предложение не отправлено\n\nотправлено"
    assert len([name for name, _, _ in gateway.calls if name == "update_card"]) == 1


def test_parts_store_note_repeated_as_whole_block_is_already_present():
    for history in ("Final note", "Earlier facts\n\nFinal note"):
        gateway = FakeCrmGateway()
        parts_store_cards(
            "create",
            transport=gateway,
            title="Synthetic",
            description=history,
            idempotency_key="create-synthetic-whole-block",
        )

        result = parts_store_cards(
            "append_note",
            transport=gateway,
            card_id="store-1",
            note="Final note",
            idempotency_key="append-synthetic-whole-block",
        )

        assert result["status"] == "already_present"
        assert result["card"]["description"] == history
        assert not any(name == "update_card" for name, _, _ in gateway.calls)


def test_parts_store_create_requires_readback_of_the_created_id():
    class WrongReadbackGateway(FakeCrmGateway):
        def invoke(self, name, arguments, *, idempotency_key=""):
            result = super().invoke(name, arguments, idempotency_key=idempotency_key)
            if name == "get_card" and result.get("ok") is True:
                result["data"]["data"]["card"]["id"] = "store-another"
            return result

    result = parts_store_cards(
        "create",
        transport=WrongReadbackGateway(),
        title="Synthetic",
        description="Synthetic facts",
        idempotency_key="create-synthetic-wrong-target",
    )

    assert result["ok"] is False
    assert result["error"] == "crm_create_unverified"
    assert result["outcome_uncertain"] is True


def _create_with_transport(gateway, *, native, monkeypatch, tmp_path, **arguments):
    if not native:
        return parts_store_cards("create", transport=gateway, **arguments)

    from mcp.server.fastmcp import FastMCP

    from autostop_manager import mcp_tools
    from autostop_manager.mcp_store_executor import StoreWorkers
    from autostop_manager.mcp_telemetry import instrument_manager_tools
    from autostop_manager.storage import StoreState

    for name in (
        "get_store_api_url",
        "get_store_read_token",
        "get_store_manage_token",
        "get_store_quote_token",
        "get_store_owner_token",
    ):
        monkeypatch.setattr(mcp_tools, name, lambda: "")
    monkeypatch.setattr(
        crm_parts_store, "get_crm_mcp_connection_config", lambda: CrmMcpConnectionConfig(configured=False)
    )

    def run(action, *, write):
        async def invoke(name, arguments, *, idempotency_key=""):
            return gateway.invoke(name, arguments, idempotency_key=idempotency_key)

        return asyncio.run(action(invoke))

    monkeypatch.setattr(crm_parts_store, "LoopbackCrmPartsStoreTransport", lambda _config: SimpleNamespace(run=run))
    server = FastMCP("synthetic-crm-create-readback")
    server.store_workers = StoreWorkers()
    mcp_tools.register_manager_tools(
        server, store=StoreState(tmp_path / "unused.sqlite3"), include_tools={"parts_store_cards"}
    )
    instrument_manager_tools(server)
    try:
        tool = server._tool_manager.get_tool("parts_store_cards")
        return asyncio.run(tool.run({"operation": "create", **arguments}))
    finally:
        server.store_workers.close()


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("actual_vehicle", ["", "Honda Civic", None, 42, {}, "missing-field"])
def test_parts_store_create_rejects_unverified_vehicle(tmp_path, monkeypatch, native, actual_vehicle):
    class ChangedVehicleGateway(FakeCrmGateway):
        def invoke(self, name, arguments, *, idempotency_key=""):
            result = super().invoke(name, arguments, idempotency_key=idempotency_key)
            if name == "create_card":
                # Change after the successful create, before Manager's independent readback.
                if actual_vehicle == "missing-field":
                    self.cards["store-1"].pop("vehicle")
                else:
                    self.cards["store-1"]["vehicle"] = actual_vehicle
            return result

    gateway = ChangedVehicleGateway()
    result = _create_with_transport(
        gateway,
        native=native,
        monkeypatch=monkeypatch,
        tmp_path=tmp_path,
        title="Synthetic",
        vehicle="Toyota Camry",
        description="Synthetic facts",
        idempotency_key="create-synthetic-vehicle",
    )

    assert result["ok"] is False
    assert result["status"] == "uncertain"
    assert result["error"] == "crm_create_unverified"
    assert result["outcome_uncertain"] is True
    assert [name for name, _, _ in gateway.calls] == ["create_card", "get_card"]
    assert gateway.calls[0][2] == "create-synthetic-vehicle"
    if native:
        assert result["tool_execution"]["outcome"] == "error"


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("vehicle", [None, "", "Toyota Camry", " Toyota  Camry ", "Toyota\t\nCamry\u00a0", " \t\n"])
def test_parts_store_create_accepts_canonical_or_default_vehicle(tmp_path, monkeypatch, native, vehicle):
    class CanonicalVehicleGateway(FakeCrmGateway):
        def invoke(self, name, arguments, *, idempotency_key=""):
            result = super().invoke(name, arguments, idempotency_key=idempotency_key)
            if name == "create_card":
                canonical = " ".join(arguments["vehicle"].split())
                self.cards["store-1"]["vehicle"] = canonical
                result["data"]["data"]["card"]["vehicle"] = canonical
            return result

    gateway = CanonicalVehicleGateway()
    arguments = {} if vehicle is None else {"vehicle": vehicle}
    result = _create_with_transport(
        gateway,
        native=native,
        monkeypatch=monkeypatch,
        tmp_path=tmp_path,
        title="Synthetic",
        idempotency_key="create-synthetic-canonical-vehicle",
        **arguments,
    )

    assert result["ok"] is True
    assert result["card"]["vehicle"] == " ".join((vehicle or "").split())
    # Readback normalization must not alter the existing write body/idempotency binding.
    assert gateway.calls[0][1]["vehicle"] == (vehicle or "").strip()
    assert [name for name, _, _ in gateway.calls] == ["create_card", "get_card"]


@pytest.mark.parametrize("vehicle", [None, 42, True, {}, []])
def test_parts_store_native_create_rejects_non_string_vehicle(tmp_path, monkeypatch, vehicle):
    from mcp.server.fastmcp.exceptions import ToolError

    gateway = FakeCrmGateway()
    with pytest.raises(ToolError):
        _create_with_transport(
            gateway,
            native=True,
            monkeypatch=monkeypatch,
            tmp_path=tmp_path,
            title="Synthetic",
            vehicle=vehicle,
            idempotency_key="create-synthetic-invalid-vehicle",
        )
    assert gateway.calls == []


def test_parts_store_append_requires_readback_of_the_requested_id():
    class WrongReadbackGateway(FakeCrmGateway):
        def invoke(self, name, arguments, *, idempotency_key=""):
            result = super().invoke(name, arguments, idempotency_key=idempotency_key)
            write_occurred = any(call_name == "update_card" for call_name, _, _ in self.calls)
            if name == "get_card" and write_occurred and result.get("ok") is True:
                result["data"]["data"]["card"]["id"] = "store-another"
            return result

    gateway = WrongReadbackGateway()
    parts_store_cards(
        "create",
        transport=gateway,
        title="Synthetic",
        description="Synthetic facts",
        idempotency_key="create-synthetic-append-target",
    )
    result = parts_store_cards(
        "append_note",
        transport=gateway,
        card_id="store-1",
        note="Synthetic next step",
        idempotency_key="append-synthetic-wrong-target",
    )

    assert result["ok"] is False
    assert result["error"] == "crm_append_unverified"
    assert result["outcome_uncertain"] is True


def test_loopback_caches_only_read_schema_and_rediscover_on_bound_mismatch(loopback_gateway, monkeypatch):
    transport, calls, replies, _ = loopback_gateway
    ok = SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {}})
    replies.extend([ok, ok])
    for i in (1, 2):
        assert transport.invoke("get_card", {"card_id": str(i)})["ok"]
    assert [name for name, _ in calls] == ["get_raw_capability_schema", "call_raw_capability", "call_raw_capability"]
    replies.extend(
        [
            SimpleNamespace(
                isError=True,
                structuredContent={
                    "ok": False,
                    "status": "blocked",
                    "summary": {"name": "get_card", "current_schema_hash": "b" * 16},
                    "warnings": ["schema_hash_mismatch_rediscover_capability"],
                },
            ),
            ok,
        ]
    )

    async def new_schema(session, name):
        assert name == "get_card"
        return "b" * 16

    monkeypatch.setattr(crm_parts_store, "_capability_schema_hash", new_schema)
    assert transport.invoke("get_card", {"card_id": "3"})["ok"]
    assert [args["schema_hash"] for name, args in calls[-2:]] == ["a" * 16, "b" * 16]
    assert "card_id" not in repr(transport._schemas)
    other = crm_parts_store.LoopbackCrmPartsStoreTransport(
        CrmMcpConnectionConfig(configured=True, url="http://127.0.0.1:8001/mcp", bearer_token="another")
    )
    assert not other._schemas


def test_loopback_refreshes_expired_reads_and_never_caches_writes(loopback_gateway, monkeypatch):
    transport, calls, replies, _ = loopback_gateway
    replies.extend([SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {}})] * 4)
    for now in [0, 61]:
        monkeypatch.setattr(crm_parts_store, "monotonic", lambda now=now: now)
        assert transport.invoke("get_card", {"card_id": "1"})["ok"]
        assert transport.invoke("update_card", {"card_id": "1"}, idempotency_key=str(now))["ok"]
    assert [args["name"] for name, args in calls if name == "get_raw_capability_schema"] == [
        "get_card",
        "update_card",
    ] * 2
