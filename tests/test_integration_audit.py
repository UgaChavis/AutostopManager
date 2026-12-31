from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
import pytest

from autostop_manager import integration_audit
from autostop_manager.integration_audit import (
    DEFAULT_STORE_ROOT,
    EXPECTED_GATEWAY_TOOLS,
    GMAIL_PROOF_FORMAT,
    audit_docs_runtime_contract,
    audit_gmail_connector,
    build_integration_audit,
)


@pytest.fixture(autouse=True)
def native_manager_probe(monkeypatch):
    calls = []

    def probe(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "diagnostic": "ok"}

    monkeypatch.setattr(integration_audit, "probe_manager_mcp", probe)
    return calls


def test_default_store_root_uses_current_publisher_checkout() -> None:
    assert DEFAULT_STORE_ROOT == Path("/opt/autostopapp")


def _write_catalog(root) -> None:
    docs = root / "docs" / "agent"
    docs.mkdir(parents=True)
    manifests = {
        "crm_mcp_catalog.json": sorted(EXPECTED_GATEWAY_TOOLS),
        "manager_mcp_catalog.json": ["agent_brief"],
    }
    for filename, names in manifests.items():
        canonical = json.dumps(names, separators=(",", ":"))
        (docs / filename).write_text(
            json.dumps(
                {
                    "format": "mcp_surface_manifest_v1",
                    "source": "test",
                    "expected_tool_count": len(names),
                    "expected_tool_names": names,
                    "schema_fingerprint": hashlib.sha256(canonical.encode()).hexdigest(),
                    "verified_at": "2026-08-25",
                }
            ),
            encoding="utf-8",
        )


def _write_gmail_runtime(plugin_root, proof_path) -> None:
    plugin_root.mkdir(parents=True)
    (plugin_root / ".codex-remote-plugin-install.json").write_text("{}", encoding="utf-8")
    skill = plugin_root / "1.0.0" / "skills" / "gmail" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Gmail", encoding="utf-8")
    proof_path.parent.mkdir(parents=True, exist_ok=True)
    proof_path.write_text(
        json.dumps(
            {
                "format": GMAIL_PROOF_FORMAT,
                "ok": True,
                "generated_at": datetime.now(UTC).isoformat(),
                "checks": {
                    "profile_read": True,
                    "labels_read": True,
                    "search_read": True,
                    "self_delivery_readback": True,
                    "self_delivery_cleanup": True,
                },
            }
        ),
        encoding="utf-8",
    )


def _write_gmail_app_runtime(plugin_root, proof_path) -> None:
    _write_gmail_runtime(plugin_root, proof_path)
    skill = plugin_root / "1.0.0" / "skills" / "gmail" / "SKILL.md"
    skill.unlink()
    manifest = plugin_root / "1.0.0" / ".codex-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps({"name": "gmail", "version": "1.0.0", "apps": "./.app.json"}),
        encoding="utf-8",
    )
    (plugin_root / "1.0.0" / ".app.json").write_text(
        json.dumps({"apps": {"gmail": {"id": "connector-test", "required": True}}}),
        encoding="utf-8",
    )


def _write_parity_checker(root, name) -> None:
    script = root / "scripts" / name
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("", encoding="utf-8")


def _parity_payload(format_name: str) -> dict:
    return {
        "ok": True,
        "format": format_name,
        "summary": {
            "actions": 10,
            "covered": 8,
            "gaps": 0,
            "intentional_exemptions": 2,
            "parity_complete": True,
            "inventory_valid": True,
        },
    }


def test_docs_runtime_contract_requires_exact_surface_manifests(tmp_path):
    _write_catalog(tmp_path)

    result = audit_docs_runtime_contract(tmp_path)

    assert result["ok"] is True
    assert all(result["checks"].values())


@pytest.mark.parametrize("payload", [None, [], True, 1, "not an object"])
def test_docs_runtime_contract_reports_non_object_manifest(tmp_path, payload):
    _write_catalog(tmp_path)
    (tmp_path / "docs" / "agent" / "manager_mcp_catalog.json").write_text(json.dumps(payload), encoding="utf-8")

    result = audit_docs_runtime_contract(tmp_path)

    assert result["ok"] is False
    assert result["error"] == "mcp_surface_manifest_invalid_structure"


@pytest.mark.parametrize("names", [None, "agent_brief", 1, [True]])
def test_docs_runtime_contract_rejects_invalid_tool_names_shape(tmp_path, names):
    _write_catalog(tmp_path)
    path = tmp_path / "docs" / "agent" / "manager_mcp_catalog.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["expected_tool_names"] = names
    path.write_text(json.dumps(payload), encoding="utf-8")

    result = audit_docs_runtime_contract(tmp_path)

    assert result["ok"] is False
    assert result["error"] == "mcp_surface_manifest_invalid_structure"


def test_gmail_connector_full_mode_requires_fresh_ref_only_proof(tmp_path):
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "gmail-proof.json"
    _write_gmail_runtime(plugin_root, proof_path)

    result = audit_gmail_connector(
        plugin_root=plugin_root,
        proof_path=proof_path,
        require_live_proof=True,
        max_age=timedelta(days=30),
    )

    assert result["ok"] is True
    assert result["proof"]["required_checks_passed"] is True


@pytest.mark.parametrize("payload", [None, [], True, 1, "not an object"])
def test_gmail_connector_reports_non_object_live_proof(tmp_path, payload):
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "gmail-proof.json"
    _write_gmail_runtime(plugin_root, proof_path)
    proof_path.write_text(json.dumps(payload), encoding="utf-8")

    result = audit_gmail_connector(
        plugin_root=plugin_root,
        proof_path=proof_path,
        require_live_proof=True,
        max_age=timedelta(days=30),
    )

    assert result["ok"] is False
    assert result["proof"]["error"] == "gmail_live_proof_invalid"


@pytest.mark.parametrize("check_value", ["false", "true", 1, False])
def test_gmail_connector_requires_boolean_true_in_proof_checks(tmp_path, check_value):
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "gmail-proof.json"
    _write_gmail_runtime(plugin_root, proof_path)
    payload = json.loads(proof_path.read_text(encoding="utf-8"))
    payload["checks"]["profile_read"] = check_value
    proof_path.write_text(json.dumps(payload), encoding="utf-8")

    result = audit_gmail_connector(
        plugin_root=plugin_root,
        proof_path=proof_path,
        require_live_proof=True,
        max_age=timedelta(days=30),
    )

    assert result["ok"] is False
    assert result["proof"]["required_checks_passed"] is False


@pytest.mark.parametrize("kind", ["parity", "gateway"])
@pytest.mark.parametrize("payload", [None, [], True, 1, "not an object"])
def test_checker_reports_non_object_json_without_crashing(tmp_path, monkeypatch, kind, payload):
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    if kind == "parity":
        _write_parity_checker(tmp_path, "parity.py")
        result = integration_audit._run_capability_parity_check(
            repo_path=tmp_path, script_name="parity.py", command_runner=runner
        )
        expected_error = "capability_parity_checker_invalid_output"
        assert len(calls) == 1
    else:
        _write_parity_checker(tmp_path, "check_agent_gateway_v2.py")
        python = tmp_path / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("", encoding="utf-8")
        monkeypatch.setattr(integration_audit.os, "environ", {})
        result = integration_audit._run_gateway_check(
            crm_path=tmp_path,
            mcp_url="http://synthetic.invalid/mcp",
            token="synthetic-token",
            exhaustive=False,
            command_runner=runner,
        )
        expected_error = "crm_gateway_checker_invalid_output"
        assert len(calls) == 2

    assert result["ok"] is False
    assert result["error"] == expected_error
    assert "synthetic-token" not in json.dumps(result)


def test_gateway_reports_invalid_failure_list_without_crashing(tmp_path, monkeypatch):
    _write_parity_checker(tmp_path, "check_agent_gateway_v2.py")
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    monkeypatch.setattr(integration_audit.os, "environ", {})

    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"ok": True, "failed_invocations": 1}))

    result = integration_audit._run_gateway_check(
        crm_path=tmp_path,
        mcp_url="http://synthetic.invalid/mcp",
        token="synthetic-token",
        exhaustive=False,
        command_runner=runner,
    )

    assert result["ok"] is False
    assert result["error"] == "crm_gateway_checker_invalid_output"


def test_gmail_connector_accepts_current_app_only_plugin_contract(tmp_path):
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "gmail-proof.json"
    _write_gmail_app_runtime(plugin_root, proof_path)

    result = audit_gmail_connector(
        plugin_root=plugin_root,
        proof_path=proof_path,
        require_live_proof=True,
        max_age=timedelta(days=30),
    )

    assert result["ok"] is True
    assert result["plugin_layout"] == "app"
    assert result["checks"]["gmail_connector_contract_present"] is True


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize(
    "age_days,reason",
    [(94, "gmail_live_proof_expired"), (-1, "gmail_live_proof_future")],
)
def test_gmail_reports_why_delivery_cannot_be_confirmed_without_refreshing_proof(tmp_path, full, age_days, reason):
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "proof.json"
    _write_gmail_app_runtime(plugin_root, proof_path)
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    proof["generated_at"] = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
    original = json.dumps(proof)
    proof_path.write_text(original, encoding="utf-8")

    result = audit_gmail_connector(
        plugin_root=plugin_root, proof_path=proof_path, require_live_proof=full, max_age=timedelta(days=30)
    )

    assert result["ok"] is False
    assert result["checks"]["gmail_connector_contract_present"]
    assert result["checks"]["live_proof_valid"] is False
    assert result["warnings"] == [reason]
    assert result["proof"]["error"] == reason
    assert result["proof"]["required_checks_passed"]
    assert proof_path.read_text(encoding="utf-8") == original


def test_gmail_connector_rejects_incomplete_app_only_plugin_contract(tmp_path):
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "gmail-proof.json"
    _write_gmail_app_runtime(plugin_root, proof_path)
    (plugin_root / "1.0.0" / ".app.json").write_text(
        json.dumps({"apps": {"gmail": {"id": "", "required": True}}}),
        encoding="utf-8",
    )

    result = audit_gmail_connector(
        plugin_root=plugin_root,
        proof_path=proof_path,
        require_live_proof=True,
        max_age=timedelta(days=30),
    )

    assert result["ok"] is False
    assert result["plugin_layout"] == "missing"
    assert result["checks"]["gmail_connector_contract_present"] is False


@pytest.mark.parametrize("native_ok", [False, True])
def test_full_integration_audit_always_includes_store_and_never_exposes_token(tmp_path, monkeypatch, native_ok):
    native_calls = []

    def probe(**kwargs):
        native_calls.append(kwargs)
        return {"ok": native_ok, "diagnostic": "synthetic"}

    monkeypatch.setattr(integration_audit, "probe_manager_mcp", probe)
    manager_root = tmp_path / "manager"
    crm_root = tmp_path / "crm"
    store_root = tmp_path / "store"
    plugin_root = tmp_path / "gmail"
    proof_path = tmp_path / "gmail-proof.json"
    _write_catalog(manager_root)
    _write_gmail_runtime(plugin_root, proof_path)
    python = crm_root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    script = crm_root / "scripts" / "check_agent_gateway_v2.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_parity_checker(crm_root, "crm_capability_parity.py")
    _write_parity_checker(store_root, "store_capability_parity.py")
    (crm_root / ".env").write_text("MINIMAL_KANBAN_MCP_BEARER_TOKEN=test-secret\n", encoding="utf-8")
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        if command[1].endswith("crm_capability_parity.py"):
            payload = _parity_payload("autostopcrm_capability_parity_v1")
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        if command[1].endswith("store_capability_parity.py"):
            payload = _parity_payload("autostop_store_capability_parity_v1")
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        payload = {
            "ok": True,
            "checks": {"tool_count_exactly_24": True, "search_web_multi_call_ok": True},
            "metrics": {"tool_count": 24},
            "failed_invocations": [],
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    result = build_integration_audit(
        full=True,
        crm_root=crm_root,
        store_root=store_root,
        manager_root=manager_root,
        gmail_plugin_root=plugin_root,
        gmail_proof_path=proof_path,
        command_runner=runner,
    )

    assert result["ok"] is native_ok
    assert native_calls == [{"store_check": True}]
    assert result["checks"]["manager_native_mcp"]["ok"] is native_ok
    assert result["scope"]["store"] is True
    assert len(calls) == 4
    gateway_calls = [(command, kwargs) for command, kwargs in calls if "--mcp-url" in command]
    assert len(gateway_calls) == 2
    assert all("--require-store" in command and "--require-web" in command for command, _ in gateway_calls)
    assert all("--exhaustive" in command for command, _ in gateway_calls)
    assert all(kwargs["env"]["MINIMAL_KANBAN_MCP_BEARER_TOKEN"] == "test-secret" for _, kwargs in gateway_calls)
    assert "test-secret" not in json.dumps(result)


def test_gateway_timeout_fails_closed_without_subprocess_details(tmp_path):
    manager_root = tmp_path / "manager"
    crm_root = tmp_path / "crm"
    plugin_root = tmp_path / "gmail"
    store_root = tmp_path / "store"
    _write_catalog(manager_root)
    _write_gmail_runtime(plugin_root, tmp_path / "proof.json")
    python = crm_root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    script = crm_root / "scripts" / "check_agent_gateway_v2.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_parity_checker(crm_root, "crm_capability_parity.py")
    _write_parity_checker(store_root, "store_capability_parity.py")
    (crm_root / ".env").write_text("MINIMAL_KANBAN_MCP_BEARER_TOKEN=hidden\n", encoding="utf-8")

    def timeout_runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"], output="sensitive-output")

    result = build_integration_audit(
        crm_root=crm_root,
        store_root=store_root,
        manager_root=manager_root,
        gmail_plugin_root=plugin_root,
        gmail_proof_path=tmp_path / "proof.json",
        command_runner=timeout_runner,
    )

    assert result["ok"] is False
    assert result["checks"]["gateway_local"]["error"] == "crm_gateway_checker_failed_to_run"
    assert result["checks"]["gateway_local"]["attempts"] == 2
    assert "sensitive-output" not in json.dumps(result)


def test_gateway_check_retries_once_and_reports_safe_recovery(tmp_path):
    manager_root = tmp_path / "manager"
    crm_root = tmp_path / "crm"
    plugin_root = tmp_path / "gmail"
    store_root = tmp_path / "store"
    proof_path = tmp_path / "gmail-proof.json"
    _write_catalog(manager_root)
    _write_gmail_runtime(plugin_root, proof_path)
    python = crm_root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    script = crm_root / "scripts" / "check_agent_gateway_v2.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _write_parity_checker(crm_root, "crm_capability_parity.py")
    _write_parity_checker(store_root, "store_capability_parity.py")
    (crm_root / ".env").write_text("MINIMAL_KANBAN_MCP_BEARER_TOKEN=retry-secret\n", encoding="utf-8")
    calls = 0

    def runner(command, **kwargs):
        nonlocal calls
        if command[1].endswith("crm_capability_parity.py"):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(_parity_payload("autostopcrm_capability_parity_v1")),
                stderr="",
            )
        if command[1].endswith("store_capability_parity.py"):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(_parity_payload("autostop_store_capability_parity_v1")),
                stderr="",
            )
        calls += 1
        if calls == 1:
            payload = {
                "ok": False,
                "error": "token environment variable is missing: PRIVATE_NAME",
            }
            return subprocess.CompletedProcess(command, 2, stdout=json.dumps(payload), stderr="")
        payload = {
            "ok": True,
            "checks": {"tool_count_exactly_24": True},
            "metrics": {"tool_count": 24},
            "failed_invocations": [],
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    result = build_integration_audit(
        crm_root=crm_root,
        store_root=store_root,
        manager_root=manager_root,
        gmail_plugin_root=plugin_root,
        gmail_proof_path=proof_path,
        command_runner=runner,
    )

    gateway = result["checks"]["gateway_local"]
    assert result["ok"] is True
    assert calls == 2
    assert gateway["attempts"] == 2
    assert gateway["recovered_after_retry"] is True
    assert gateway["warnings"] == ["crm_gateway_check_recovered_after_retry"]
    assert "retry-secret" not in json.dumps(result)


_CRM_ID = "a" * 64
_CRM_REVISION = "b" * 40
_CRM_INSPECT = f'{_CRM_ID} healthy autostopcrm {_CRM_REVISION} [{{"HostIp":"127.0.0.1","HostPort":"8001"}}]'


def _quick_gateway(runner):
    return integration_audit._run_gateway_check(
        crm_path=integration_audit.DEFAULT_CRM_ROOT,
        mcp_url="http://127.0.0.1:8001/mcp",
        token="host-test-secret",
        exhaustive=False,
        command_runner=runner,
    )


def test_live_quick_gateway_checks_host_and_runs_exact_healthy_container(monkeypatch):
    calls = []
    pings = []

    def ping(url, **kwargs):
        pings.append(url)
        assert kwargs["headers"]["Authorization"] == "Bearer host-test-secret"
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert kwargs["json"]["method"] == "ping"
        return integration_audit.httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    def runner(command, **kwargs):
        calls.append(command)
        assert "host-test-secret" not in repr((command, kwargs))
        assert command[:2] == ["/usr/bin/docker", "--host=unix:///var/run/docker.sock"]
        assert set(kwargs["env"]) == {"PATH"}
        if "inspect" in command:
            assert command[-1] == "autostopcrm"
            return subprocess.CompletedProcess(command, 0, _CRM_INSPECT + "\n")
        assert command[2:] == [
            "exec",
            _CRM_ID,
            "python",
            "-B",
            "/app/scripts/check_agent_gateway_v2.py",
            "--mcp-url",
            "http://127.0.0.1:41831/mcp",
            "--require-web",
            "--require-store",
        ]
        return subprocess.CompletedProcess(command, 0, '{"ok":true,"checks":{"agent":true}}')

    monkeypatch.setattr(integration_audit.httpx, "post", ping)
    result = _quick_gateway(runner)
    assert result["ok"] and result["checks"] == {"agent": True}
    assert result["revision"] == _CRM_REVISION
    assert pings == ["http://127.0.0.1:8001/mcp"]
    assert len(calls) == 2
    assert "host-test-secret" not in repr(result)


@pytest.mark.parametrize(
    "inspect",
    [
        None,
        "invalid",
        _CRM_INSPECT.replace("healthy", "starting"),
        _CRM_INSPECT.replace(_CRM_ID, "--invalid"),
        _CRM_INSPECT.replace(_CRM_REVISION, "-"),
        _CRM_INSPECT.replace("autostopcrm", "different"),
        _CRM_INSPECT.replace("8001", "8002"),
        _CRM_INSPECT.replace("127.0.0.1", "0.0.0.0"),
        _CRM_INSPECT.replace("[", "x"),
        _CRM_INSPECT.replace("]", ',{"HostIp":"0.0.0.0","HostPort":"8001"}]'),
    ],
)
def test_quick_gateway_refuses_unverified_runtime_without_checkout_fallback(monkeypatch, inspect):
    def runner(command, **kwargs):
        assert "inspect" in command
        if inspect is None:
            raise OSError("private host detail")
        return subprocess.CompletedProcess(command, 0, inspect, "private host detail")

    monkeypatch.setattr(integration_audit.httpx, "post", lambda *a, **kw: pytest.fail("unverified port"))
    result = _quick_gateway(runner)
    assert result["error"] == "crm_gateway_runtime_unverified"
    assert "private" not in repr(result)


@pytest.mark.parametrize("status", [None, 401, 302, 200])
def test_quick_gateway_still_requires_the_published_endpoint(monkeypatch, status):
    def ping(url, **kwargs):
        if status is None:
            raise integration_audit.httpx.ConnectTimeout("private failure")
        return integration_audit.httpx.Response(status, json={"error": "private failure"})

    def runner(command, **kwargs):
        assert "inspect" in command
        return subprocess.CompletedProcess(command, 0, _CRM_INSPECT)

    monkeypatch.setattr(integration_audit.httpx, "post", ping)
    result = _quick_gateway(runner)
    assert result["error"] == "crm_gateway_local_ping_failed"
    assert "private" not in repr(result)


@pytest.mark.parametrize("exhaustive", [False, True])
def test_custom_url_and_full_gateway_keep_the_selected_project(tmp_path, monkeypatch, exhaustive):
    monkeypatch.setattr(integration_audit, "DEFAULT_CRM_ROOT", tmp_path)
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").touch()
    _write_parity_checker(tmp_path, "check_agent_gateway_v2.py")
    url = integration_audit.DEFAULT_LOCAL_MCP_URL if exhaustive else "http://localhost:9000/mcp"

    def runner(command, **kwargs):
        assert command[0] == str(tmp_path / ".venv/bin/python")
        assert command[1] == str(tmp_path / "scripts/check_agent_gateway_v2.py")
        assert command[3] == url
        assert ("--exhaustive" in command) == exhaustive
        assert kwargs["cwd"] == tmp_path
        return subprocess.CompletedProcess(command, 0, '{"ok":true}')

    result = integration_audit._run_gateway_check(
        crm_path=tmp_path, mcp_url=url, token="synthetic", exhaustive=exhaustive, command_runner=runner
    )
    assert result["ok"] and "revision" not in result
