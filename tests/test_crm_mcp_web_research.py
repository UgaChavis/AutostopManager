from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

from autostop_manager import config, crm_mcp_web_research as crm_transport, j1_fetch, mcp_server


def _connection() -> config.CrmMcpConnectionConfig:
    return config.CrmMcpConnectionConfig(
        configured=True,
        url="http://127.0.0.1:8001/mcp",
        bearer_token="synthetic-manager-only-bearer",
    )


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        pytest.param(float("nan"), 8.0, id="nan"),
        pytest.param(float("inf"), 8.0, id="infinity"),
        pytest.param(float("-inf"), 8.0, id="negative-infinity"),
        pytest.param(10**1000, 8.0, id="overflowing-integer"),
        pytest.param(True, 8.0, id="boolean"),
        pytest.param(0, 8.0, id="zero"),
        pytest.param("invalid", 8.0, id="invalid-text"),
        pytest.param(0.5, 0.5, id="fractional-budget"),
        pytest.param(60, 10.0, id="clamped-budget"),
    ],
)
def test_transport_normalizes_timeout_before_starting_a_session(monkeypatch, requested, expected):
    captured = []

    async def invoke(_self, _capability, _arguments, timeout_seconds):
        captured.append(timeout_seconds)
        return {"ok": True}

    monkeypatch.setattr(crm_transport.LoopbackCrmMcpWebResearchTransport, "_invoke_async", invoke)
    transport = crm_transport.LoopbackCrmMcpWebResearchTransport(_connection(), timeout_seconds=requested)

    assert transport.invoke("research_part_public_evidence", {}) == {"ok": True}
    assert captured == [expected]


def test_crm_mcp_config_uses_manager_environment_and_rejects_non_loopback(monkeypatch):
    monkeypatch.delenv(config.CRM_MCP_URL_ENV, raising=False)
    monkeypatch.delenv(config.CRM_MCP_BEARER_TOKEN_ENV, raising=False)
    assert config.get_crm_mcp_connection_config() == config.CrmMcpConnectionConfig(configured=False)
    assert crm_transport.build_crm_mcp_web_research_gateway(config.CrmMcpConnectionConfig(configured=False)) is None

    monkeypatch.setenv(config.CRM_MCP_URL_ENV, "http://127.0.0.1:8001/mcp")
    monkeypatch.setenv(config.CRM_MCP_BEARER_TOKEN_ENV, "synthetic-manager-only-bearer")
    connection = config.get_crm_mcp_connection_config()
    assert connection.configured is True
    assert connection.url == "http://127.0.0.1:8001/mcp"
    assert connection.bearer_token == "synthetic-manager-only-bearer"
    assert "synthetic-manager-only-bearer" not in repr(connection)

    for url in (
        "https://127.0.0.1:8001/mcp",
        "http://localhost:8001/mcp",
        "http://192.0.2.1:8001/mcp",
        "http://user:password@127.0.0.1:8001/mcp",
        "http://127.0.0.1:8001/mcp?token=private",
        "http://127.0.0.1:8001/another-route",
        "http://127.0.0.1:41831/mcp",
    ):
        monkeypatch.setenv(config.CRM_MCP_URL_ENV, url)
        assert config.get_crm_mcp_connection_config().error_code == "crm_mcp_configuration_invalid"


def test_transport_discovers_schema_then_calls_only_part_evidence_with_hash(monkeypatch):
    captured: dict[str, object] = {"calls": []}
    now = 0.0
    monkeypatch.setattr(crm_transport, "monotonic", lambda: now)

    class FakeHttpClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    @asynccontextmanager
    async def fake_stream(url, *, http_client):
        captured["url"] = url
        captured["http_client"] = http_client
        yield object(), object(), lambda: None

    class FakeSession:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def initialize(self):
            captured["initialized"] = True

        async def call_tool(self, name, arguments, **kwargs):
            captured["calls"].append((name, arguments, kwargs))
            if name == "get_raw_capability_schema":
                return SimpleNamespace(
                    isError=False,
                    structuredContent={
                        "ok": True,
                        "summary": {
                            "name": "research_part_public_evidence",
                            "risk": "read",
                            "schema_hash": "a" * 16,
                        },
                        "data": {"input_schema": {"type": "object"}},
                    },
                )
            return SimpleNamespace(
                isError=False,
                structuredContent={
                    "ok": True,
                    "data": {
                        "ok": True,
                        "results": [{"url": "https://partsouq.com/catalog/1712024"}],
                    },
                },
            )

    monkeypatch.setattr(crm_transport.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(crm_transport, "streamable_http_client", fake_stream)
    monkeypatch.setattr(crm_transport, "ClientSession", FakeSession)

    transport = crm_transport.LoopbackCrmMcpWebResearchTransport(_connection())
    capability = "research_part_public_evidence"
    result = transport.invoke(capability, {"query": "FORD 1712024", "limit": 3})

    assert result == {
        "ok": True,
        "data": {"ok": True, "results": [{"url": "https://partsouq.com/catalog/1712024"}]},
    }
    assert captured["initialized"] is True
    assert captured["url"] == "http://127.0.0.1:8001/mcp"
    assert captured["client_kwargs"] == {
        "timeout": crm_transport.CRM_MCP_E8_TIMEOUT_SECONDS,
        "follow_redirects": False,
        "headers": {"Authorization": "Bearer synthetic-manager-only-bearer"},
        "trust_env": False,
    }
    assert captured["calls"] == [
        ("get_raw_capability_schema", {"name": "research_part_public_evidence"}, captured["calls"][0][2]),
        (
            "call_raw_capability",
            {
                "name": "research_part_public_evidence",
                "arguments": {"query": "FORD 1712024", "limit": 3},
                "schema_hash": "a" * 16,
                "allow_large_output": False,
            },
            captured["calls"][1][2],
        ),
    ]
    for index in range(4):
        assert transport.invoke(capability, {"query": f"SYNTHETIC-{index}"})["ok"]
    assert [call[0] for call in captured["calls"]] == ["get_raw_capability_schema"] + ["call_raw_capability"] * 5

    now = 60.0
    assert transport.invoke(capability, {"query": "EXPIRED"})["ok"]
    assert [call[0] for call in captured["calls"]][-2:] == ["get_raw_capability_schema", "call_raw_capability"]
    another = crm_transport.LoopbackCrmMcpWebResearchTransport(_connection())
    assert another.invoke(capability, {"query": "INDEPENDENT"})["ok"]
    assert [call[0] for call in captured["calls"]][-2:] == ["get_raw_capability_schema", "call_raw_capability"]


@pytest.mark.parametrize("failure", ["changed", "changed_again", "unrelated"])
@pytest.mark.parametrize("cache_state", ["warm", "empty", "expired"])
def test_only_exact_schema_mismatch_retries_read_once(monkeypatch, failure, cache_state):
    capability = "research_part_public_evidence"
    hash_a, hash_b, hash_c = "a" * 16, "b" * 16, "c" * 16
    schema_hash = hash_a
    change_after_discovery = False
    now = 0.0
    monkeypatch.setattr(crm_transport, "monotonic", lambda: now)
    calls = []
    timeout = timedelta(seconds=2)
    arguments = {"query": "SYNTHETIC"}

    async def call_tool(name, request, *, read_timeout_seconds):
        nonlocal schema_hash, change_after_discovery
        assert read_timeout_seconds == timeout
        if name == "get_raw_capability_schema":
            discovered_hash = schema_hash
            calls.append(("schema", discovered_hash))
            if change_after_discovery:
                schema_hash = hash_b
                change_after_discovery = False
            return SimpleNamespace(
                isError=False,
                structuredContent={
                    "ok": True,
                    "summary": {"name": capability, "risk": "read", "schema_hash": discovered_hash},
                    "data": {"input_schema": {"type": "object"}},
                },
            )
        sent_hash = request["schema_hash"]
        assert request["arguments"] == arguments
        calls.append(("read", sent_hash))
        mismatch_hash = hash_c if failure == "changed_again" and sent_hash == hash_b else schema_hash
        if sent_hash == mismatch_hash:
            return SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {"results": []}})
        return SimpleNamespace(
            isError=True,
            structuredContent={
                "ok": False,
                "status": "blocked",
                "summary": {"name": capability, "current_schema_hash": mismatch_hash},
                "warnings": [
                    "not_authorized" if failure == "unrelated" else "schema_hash_mismatch_rediscover_capability"
                ],
            },
        )

    transport = crm_transport.LoopbackCrmMcpWebResearchTransport(_connection())
    session = SimpleNamespace(call_tool=call_tool)
    if cache_state != "empty":
        assert asyncio.run(transport._invoke_capability(session, capability, arguments, timeout))["ok"]
    calls.clear()
    if cache_state == "expired":
        now = 60.0
    if cache_state == "warm":
        schema_hash = hash_b
    else:
        change_after_discovery = True

    result = asyncio.run(transport._invoke_capability(session, capability, arguments, timeout))
    initial_calls = [("schema", hash_a)] if cache_state != "warm" else []
    if failure == "unrelated":
        assert not result["ok"]
        assert calls == [*initial_calls, ("read", hash_a)]
    else:
        assert calls == [*initial_calls, ("read", hash_a), ("schema", hash_b), ("read", hash_b)]
        assert result["ok"] is (failure == "changed")
        calls.clear()
        schema_hash = hash_c if failure == "changed_again" else hash_b
        assert asyncio.run(transport._invoke_capability(session, capability, arguments, timeout))["ok"]
        expected = [("schema", hash_c), ("read", hash_c)] if failure == "changed_again" else [("read", hash_b)]
        assert calls == expected


@pytest.mark.parametrize(
    ("capability", "upstream_failure"),
    [("search_web_multi", False), ("fetch_page_excerpt", False), ("search_web_multi", True)],
)
def test_transport_unwraps_nested_crm_raw_envelope_for_search_and_page(monkeypatch, capability, upstream_failure):
    class FakeHttpClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    @asynccontextmanager
    async def fake_stream(*_args, **_kwargs):
        yield object(), object(), lambda: None

    raw_data = (
        {
            "results": [{"url": "https://example.com/part", "title": "Public part"}],
            "providers": [{"provider": "searxng", "status": "success"}],
        }
        if capability == "search_web_multi"
        else {"ok": True, "final_url": "https://example.com/part", "excerpt": "x" * 8000}
    )

    class FakeSession:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def initialize(self):
            pass

        async def call_tool(self, name, _arguments, **_kwargs):
            if name == "get_raw_capability_schema":
                return SimpleNamespace(
                    isError=False,
                    structuredContent={
                        "ok": True,
                        "summary": {"name": capability, "risk": "read", "schema_hash": "a" * 16},
                        "data": {"input_schema": {"type": "object"}},
                    },
                )
            assert _arguments["allow_large_output"] is (capability == "fetch_page_excerpt")
            inner = (
                {"ok": False, "error": {"code": "web_search_provider_failed", "retryable": True}}
                if upstream_failure
                else {"ok": True, "data": raw_data}
            )
            return SimpleNamespace(isError=False, structuredContent={"ok": True, "data": inner})

    monkeypatch.setattr(crm_transport.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(crm_transport, "streamable_http_client", fake_stream)
    monkeypatch.setattr(crm_transport, "ClientSession", FakeSession)
    gateway = crm_transport.build_crm_mcp_web_research_gateway(_connection())
    assert gateway is not None

    if upstream_failure:
        result = gateway.search_web_multi(query="front pads")
        assert result["ok"] is False
        assert result["error"] == {"code": "web_search_provider_failed", "retryable": True}
        return
    if capability == "search_web_multi":
        result = gateway.search_web_multi(query="front pads")
        assert len(result["results"]) == 1
        assert result["providers"][0]["provider"] == "searxng"
    else:
        result = gateway.fetch_page_excerpt(url="https://example.com/part", max_chars=8000)
        assert result["excerpt"] == "x" * 8000
        assert result["delivered_chars"] == result["excerpt_limit_chars"] == 8000
    assert result["ok"] is True


@pytest.fixture
def crm_page_failure(monkeypatch):
    capability = "fetch_page_excerpt"
    schema_hash = "a" * 16
    envelope = {
        "format": "agent_envelope_v2",
        "ok": False,
        "status": "failed",
        "run_id": None,
        "summary": {"name": capability, "risk": "read", "schema_hash": schema_hash},
        "data": {
            "ok": False,
            "error": {"code": "unsupported_media", "retryable": False},
            "status_code": 200,
            "content_type": "application/pdf",
            "cause_unknown": False,
            "final_url": "https://cdn.example.com/download.pdf",
        },
        "warnings": ["raw_capability_failed"],
    }
    calls = []

    async def invoke_session(self, name, arguments, timeout_seconds):
        async def call_tool(tool_name, request, *, read_timeout_seconds):
            calls.append(tool_name)
            if tool_name == "get_raw_capability_schema":
                return CallToolResult(
                    content=[],
                    structuredContent={
                        "ok": True,
                        "summary": {"name": capability, "risk": "read", "schema_hash": schema_hash},
                        "data": {"input_schema": {"type": "object"}},
                    },
                )
            assert tool_name == "call_raw_capability"
            assert request["name"] == capability
            assert request["schema_hash"] == schema_hash
            assert request["allow_large_output"] is True
            text_summary = {key: value for key, value in envelope.items() if key != "data"}
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=json.dumps(text_summary))],
                structuredContent=envelope,
            )

        session = SimpleNamespace(call_tool=call_tool)
        return await self._invoke_capability(session, name, arguments, timedelta(seconds=timeout_seconds))

    monkeypatch.setattr(crm_transport.LoopbackCrmMcpWebResearchTransport, "_invoke_session", invoke_session)
    gateway = crm_transport.build_crm_mcp_web_research_gateway(_connection())
    assert gateway is not None
    return gateway, envelope, calls


@pytest.mark.parametrize(
    ("code", "status", "mime", "unknown", "use_pdf"),
    [
        ("unsupported_media", 200, "application/pdf", False, True),
        ("unsupported_media", 200, "application/pdf", True, False),
        ("unsupported_media", 200, "image/png", False, False),
        ("unsupported_media", 0, "application/pdf", False, False),
        ("http_not_found", 404, "application/pdf", False, False),
        ("access_restricted", 403, "application/pdf", False, False),
        ("rate_limited", 429, "application/pdf", False, False),
        ("robots_disallowed", 0, "", False, False),
    ],
)
def test_raw_crm_failure_reaches_guarded_pdf_or_preserves_diagnostics(
    monkeypatch, crm_page_failure, code, status, mime, unknown, use_pdf
):
    gateway, envelope, calls = crm_page_failure
    error = {"code": code, "retryable": status == 429}
    envelope["data"].update(error=error, status_code=status, content_type=mime, cause_unknown=unknown)
    url = "https://example.com/catalogue"
    pdf_calls = []

    def fetch(url, *, allow_browser):
        pdf_calls.append((url, allow_browser))
        return {"ok": True, "kind": "pdf", "url": url, "text": "Brake catalogue"}

    monkeypatch.setattr(j1_fetch, "fetch_document", fetch)
    result = gateway.fetch_page_excerpt(url=url)

    assert calls == ["get_raw_capability_schema", "call_raw_capability"]
    assert pdf_calls == ([(url, False)] if use_pdf else [])
    assert result["ok"] is use_pdf
    if use_pdf:
        assert result["excerpt"] == "Brake catalogue"
        assert result["acquisition_method"] == "guarded_static_pdf"
    else:
        assert result["error"] == error
        assert result["status_code"] == status
        assert result["content_type"] == mime
        assert result["cause_unknown"] is unknown


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        (None, "format", "another_format"),
        (None, "status", "blocked"),
        (None, "run_id", 42),
        (None, "run_id", "remove"),
        ("summary", "name", "search_web_multi"),
        ("summary", "risk", "write"),
        ("summary", "schema_hash", "b" * 16),
        ("data", "ok", True),
    ],
)
def test_unbound_crm_failure_cannot_trigger_pdf(monkeypatch, crm_page_failure, section, field, value):
    gateway, envelope, calls = crm_page_failure
    fields = envelope[section] if section else envelope
    if value == "remove":
        fields.pop(field)
    else:
        fields[field] = value
    monkeypatch.setattr(j1_fetch, "fetch_document", lambda *_args, **_kwargs: pytest.fail("forbidden fallback"))

    result = gateway.fetch_page_excerpt(url="https://example.com/catalogue")

    assert calls == ["get_raw_capability_schema", "call_raw_capability"]
    assert result["error"] == {"code": "crm_mcp_capability_failed", "retryable": True}
    assert result["cause_unknown"] is True


def test_configured_transport_error_is_structured_and_never_uses_local_fallback(monkeypatch):
    @asynccontextmanager
    async def failed_stream(*_args, **_kwargs):
        raise RuntimeError("private bearer must not escape")
        yield  # pragma: no cover

    monkeypatch.setattr(crm_transport, "streamable_http_client", failed_stream)
    gateway = crm_transport.build_crm_mcp_web_research_gateway(_connection())
    assert gateway is not None

    result = gateway.research_part_public_evidence(query="FORD 1712024")

    assert result["ok"] is False
    assert result["fallback_used"] is False
    assert result["error"] == {"code": "crm_mcp_transport_failed", "retryable": True}
    assert "private bearer" not in json.dumps(result)


@pytest.mark.parametrize(
    ("capability", "minimum_timeout"),
    [
        ("search_web_multi", 30.0),
        ("fetch_page_excerpt", 20.0),
    ],
)
def test_generic_e8_capabilities_are_allowed_with_page_appropriate_timeout(monkeypatch, capability, minimum_timeout):
    captured = {}

    async def fake_invoke(self, name, arguments, timeout_seconds):
        captured.update(name=name, arguments=arguments, timeout_seconds=timeout_seconds)
        return {"ok": True, "data": {"ok": True}}

    monkeypatch.setattr(crm_transport.LoopbackCrmMcpWebResearchTransport, "_invoke_async", fake_invoke)
    transport = crm_transport.LoopbackCrmMcpWebResearchTransport(_connection())
    args = {"query": "front pads"} if capability == "search_web_multi" else {"url": "https://example.com/part"}

    assert transport.invoke(capability, args)["ok"] is True
    assert captured == {"name": capability, "arguments": args, "timeout_seconds": minimum_timeout}
    assert transport.invoke("store_management_action", args) == {
        "ok": False,
        "error": {"code": "crm_mcp_capability_not_allowed", "retryable": False},
    }
    assert transport.invoke("fetch_page_browser", {"url": "https://example.com/part"}) == {
        "ok": False,
        "error": {"code": "crm_mcp_capability_not_allowed", "retryable": False},
    }


def test_mcp_server_installs_optional_crm_gateway(monkeypatch):
    installed = []

    class FakeServer:
        def __init__(self, **_kwargs):
            pass

    gateway = object()
    monkeypatch.setattr(mcp_server, "FastMCP", FakeServer)
    monkeypatch.setattr(mcp_server, "load_runtime_env", lambda: None)
    monkeypatch.setattr(mcp_server, "build_crm_mcp_web_research_gateway", lambda: gateway)
    monkeypatch.setattr(mcp_server, "install_web_research_gateway", installed.append)
    monkeypatch.setattr(mcp_server, "get_mcp_host", lambda: "127.0.0.1")
    monkeypatch.setattr(mcp_server, "get_mcp_port", lambda: 41931)
    monkeypatch.setattr(mcp_server, "get_mcp_path", lambda: "/mcp")
    monkeypatch.setattr(mcp_server, "register_manager_tools", lambda _server: None)
    monkeypatch.setattr(mcp_server, "assert_manager_mcp_surface", lambda _server: None)

    mcp_server.build_server()

    assert installed == [gateway]
