from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from .config import PROJECT_ROOT
from .mcp_probe import probe_manager_mcp


INTEGRATION_AUDIT_FORMAT = "autostop_integration_audit_v1"
GMAIL_PROOF_FORMAT = "autostop_gmail_integration_proof_v1"
DEFAULT_CRM_ROOT = Path("/opt/autostopcrm")
DEFAULT_LOCAL_MCP_URL = "http://127.0.0.1:8001/mcp"
_LOCAL_DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
DEFAULT_STORE_ROOT = Path("/opt/autostopapp")
DEFAULT_GMAIL_PLUGIN_ROOT = Path("/root/.codex/plugins/cache/openai-curated-remote/gmail")
DEFAULT_GMAIL_PROOF_PATH = Path("/var/lib/autostop-manager/integration/gmail-proof.json")
EXPECTED_GATEWAY_TOOLS = frozenset(
    {
        "agent_board_digest",
        "agent_board_workflow",
        "agent_bootstrap",
        "agent_document_workflow",
        "agent_entity_context",
        "agent_finance_workflow",
        "agent_inventory_workflow",
        "agent_search",
        "call_raw_capability",
        "complete_external_step",
        "discover_raw_capabilities",
        "get_connector_identity",
        "get_raw_capability_schema",
        "get_runtime_status",
        "list_agent_workflows",
        "ping_connector",
        "prepare_action_contract",
        "start_workflow",
        "workflow_cancel",
        "workflow_checkpoint",
        "workflow_resume",
        "workflow_status",
        "workflow_transition",
        "workflow_wait_for_external",
    }
)
_GMAIL_REQUIRED_PROOF_CHECKS = frozenset(
    {"profile_read", "labels_read", "search_read", "self_delivery_readback", "self_delivery_cleanup"}
)


def build_integration_audit(
    *,
    full: bool = False,
    crm_root: Path | str = DEFAULT_CRM_ROOT,
    store_root: Path | str = DEFAULT_STORE_ROOT,
    manager_root: Path | str = PROJECT_ROOT,
    local_mcp_url: str = DEFAULT_LOCAL_MCP_URL,
    public_mcp_url: str = "https://crm.autostopcrm.ru/mcp",
    gmail_plugin_root: Path | str = DEFAULT_GMAIL_PLUGIN_ROOT,
    gmail_proof_path: Path | str = DEFAULT_GMAIL_PROOF_PATH,
    gmail_proof_max_age_days: int = 30,
    command_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    started = time.monotonic()
    crm_path = Path(crm_root)
    store_path = Path(store_root)
    manager_path = Path(manager_root)
    checks: dict[str, dict[str, Any]] = {}

    checks["docs_runtime_contract"] = audit_docs_runtime_contract(manager_path)
    checks["manager_native_mcp"] = probe_manager_mcp(store_check=True)
    checks["gmail_connector"] = audit_gmail_connector(
        plugin_root=Path(gmail_plugin_root),
        proof_path=Path(gmail_proof_path),
        require_live_proof=full,
        max_age=timedelta(days=max(1, int(gmail_proof_max_age_days))),
    )
    checks["crm_capability_parity"] = _run_capability_parity_check(
        repo_path=crm_path,
        script_name="crm_capability_parity.py",
        command_runner=command_runner,
    )
    checks["store_capability_parity"] = _run_capability_parity_check(
        repo_path=store_path,
        script_name="store_capability_parity.py",
        command_runner=command_runner,
    )

    token = _read_env_value(crm_path / ".env", "MINIMAL_KANBAN_MCP_BEARER_TOKEN")
    if not token:
        checks["gateway_local"] = _failed_check("crm_gateway_token_missing")
    else:
        checks["gateway_local"] = _run_gateway_check(
            crm_path=crm_path,
            mcp_url=local_mcp_url,
            token=token,
            exhaustive=full,
            command_runner=command_runner,
        )
        if full:
            checks["gateway_public"] = _run_gateway_check(
                crm_path=crm_path,
                mcp_url=public_mcp_url,
                token=token,
                exhaustive=True,
                command_runner=command_runner,
            )

    failed = sorted(name for name, payload in checks.items() if not payload.get("ok"))
    return {
        "ok": not failed,
        "format": INTEGRATION_AUDIT_FORMAT,
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "full" if full else "quick",
        "scope": {"crm": True, "gmail": True, "store": True},
        "summary": {
            "checks_total": len(checks),
            "checks_passed": len(checks) - len(failed),
            "checks_failed": len(failed),
            "failed_checks": failed,
            "duration_ms": round((time.monotonic() - started) * 1000),
        },
        "checks": checks,
        "data_included": False,
    }


def _run_capability_parity_check(
    *,
    repo_path: Path,
    script_name: str,
    command_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    script = repo_path / "scripts" / script_name
    if not script.is_file():
        return _failed_check("capability_parity_checker_missing")
    repo_python = repo_path / ".venv" / "bin" / "python"
    python = repo_python if repo_python.is_file() else Path(sys.executable)
    command = [
        str(python),
        str(script),
        "--format",
        "json",
        "--require-complete",
    ]
    started = time.monotonic()
    try:
        completed = command_runner(
            command,
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result = _failed_check("capability_parity_checker_failed_to_run")
    else:
        try:
            payload = json.loads(completed.stdout)
            if not isinstance(payload, dict):
                raise ValueError("capability parity output must be an object")
        except (TypeError, ValueError):
            result = {
                **_failed_check("capability_parity_checker_invalid_output"),
                "exit_code": completed.returncode,
            }
        else:
            summary = payload.get("summary")
            if not isinstance(summary, dict):
                summary = {}
            safe_summary = {
                str(name): value
                for name, value in summary.items()
                if isinstance(value, (int, float, bool)) and not isinstance(value, str)
            }
            complete = (
                safe_summary.get("parity_complete") is True
                and safe_summary.get("gaps") == 0
                and safe_summary.get("inventory_valid") is True
            )
            ok = completed.returncode == 0 and payload.get("ok") is True and complete
            result = {
                "ok": ok,
                "status": "healthy" if ok else "failed",
                "exit_code": completed.returncode,
                "format": str(payload.get("format") or "")[:80],
                "summary": safe_summary,
                "data_included": False,
            }
            if not ok:
                error = "capability_parity_incomplete" if payload.get("ok") is True else "capability_parity_invalid"
                result["error"] = error
                result["warnings"] = [error]
    result["duration_ms"] = round((time.monotonic() - started) * 1000)
    return result


def audit_docs_runtime_contract(manager_root: Path) -> dict[str, Any]:
    catalog_paths = {
        "crm": manager_root / "docs" / "agent" / "crm_mcp_catalog.json",
        "manager": manager_root / "docs" / "agent" / "manager_mcp_catalog.json",
    }
    try:
        catalogs = {name: json.loads(path.read_text(encoding="utf-8-sig")) for name, path in catalog_paths.items()}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _failed_check("mcp_surface_manifest_unreadable")
    if any(
        not isinstance(payload, dict)
        or not isinstance(payload.get("expected_tool_names"), list)
        or not all(isinstance(item, str) for item in payload["expected_tool_names"])
        for payload in catalogs.values()
    ):
        return _failed_check("mcp_surface_manifest_invalid_structure")
    tools = {
        name: sorted({str(item) for item in payload.get("expected_tool_names") or []})
        for name, payload in catalogs.items()
    }
    validations = {
        "visible_tool_names_exact": set(tools["crm"]) == EXPECTED_GATEWAY_TOOLS,
    }
    for name, payload in catalogs.items():
        validations[f"{name}_manifest_valid"] = (
            payload.get("format") == "mcp_surface_manifest_v1"
            and payload.get("expected_tool_count") == len(tools[name])
            and bool(re.fullmatch(r"[0-9a-f]{64}", str(payload.get("schema_fingerprint") or "")))
        )
    return {
        "ok": all(validations.values()),
        "status": "healthy" if all(validations.values()) else "failed",
        "checks": validations,
        "warnings": sorted(name for name, ok in validations.items() if not ok),
    }


def audit_gmail_connector(
    *,
    plugin_root: Path,
    proof_path: Path,
    require_live_proof: bool,
    max_age: timedelta,
) -> dict[str, Any]:
    install_metadata = plugin_root / ".codex-remote-plugin-install.json"
    skill_files = sorted(plugin_root.glob("*/skills/gmail/SKILL.md"))
    skill_present = any(path.is_file() for path in skill_files)
    app_connector_present = _gmail_app_connector_present(plugin_root)
    checks = {
        "plugin_install_metadata_present": install_metadata.is_file(),
        "gmail_connector_contract_present": skill_present or app_connector_present,
    }
    warnings: list[str] = []
    proof_summary = {"required": require_live_proof, "present": proof_path.is_file()}
    if proof_path.is_file():
        proof = _read_gmail_proof(proof_path, max_age=max_age)
        proof_summary.update(proof)
        checks["live_proof_valid"] = bool(proof.get("ok"))
        if not checks["live_proof_valid"]:
            warnings.append(str(proof.get("error") or "gmail_live_proof_invalid"))
    elif require_live_proof:
        checks["live_proof_valid"] = False
        warnings.append("gmail_live_proof_missing")
    else:
        warnings.append("gmail_live_proof_not_required_in_quick_mode")
    ok = all(checks.values())
    return {
        "ok": ok,
        "status": "healthy" if ok else "failed",
        "checks": checks,
        "plugin_layout": "skill" if skill_present else "app" if app_connector_present else "missing",
        "proof": proof_summary,
        "warnings": warnings,
    }


def _gmail_app_connector_present(plugin_root: Path) -> bool:
    for manifest_path in sorted(plugin_root.glob("*/.codex-plugin/plugin.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if manifest.get("name") != "gmail" or manifest.get("apps") != "./.app.json":
                continue
            app_config = json.loads((manifest_path.parents[1] / ".app.json").read_text(encoding="utf-8-sig"))
            gmail_app = app_config.get("apps", {}).get("gmail")
        except (AttributeError, OSError, UnicodeError, json.JSONDecodeError):
            continue
        if (
            isinstance(gmail_app, dict)
            and isinstance(gmail_app.get("id"), str)
            and bool(gmail_app["id"].strip())
            and gmail_app.get("required") is True
        ):
            return True
    return False


def _read_gmail_proof(path: Path, *, max_age: timedelta) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError("Gmail proof must be an object")
        generated_at = datetime.fromisoformat(str(payload.get("generated_at") or ""))
        if generated_at.tzinfo is None:
            generated_at = generated_at.replace(tzinfo=UTC)
        age = datetime.now(UTC) - generated_at.astimezone(UTC)
        proof_checks = payload.get("checks")
        if not isinstance(proof_checks, dict):
            proof_checks = {}
        required_ok = all(proof_checks.get(name) is True for name in _GMAIL_REQUIRED_PROOF_CHECKS)
        error = ""
        if payload.get("format") != GMAIL_PROOF_FORMAT or payload.get("ok") is not True or not required_ok:
            error = "gmail_live_proof_invalid"
        elif age < timedelta(0):
            error = "gmail_live_proof_future"
        elif age > max_age:
            error = "gmail_live_proof_expired"
        return {
            "ok": not error,
            "age_seconds": max(0, round(age.total_seconds())),
            "required_checks_passed": required_ok,
            **({"error": error} if error else {}),
        }
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        return {"ok": False, "error": "gmail_live_proof_invalid"}


def _gateway_runtime(command_runner: Callable[..., subprocess.CompletedProcess[str]]) -> tuple[str, str] | None:
    # Only request public identifiers and the published port. Never inspect the container environment.
    template = (
        '{{.Id}} {{.State.Health.Status}} {{index .Config.Labels "com.docker.compose.service"}} '
        '{{index .Config.Labels "org.opencontainers.image.revision"}} {{json (index .NetworkSettings.Ports "41831/tcp")}}'
    )
    try:
        result = command_runner(
            [*_LOCAL_DOCKER, "inspect", "--type", "container", "--format", template, "autostopcrm"],
            env={"PATH": os.defpath},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode:
            return None
        container, health, service, revision, bindings = result.stdout.strip().split(" ", 4)
        if health != "healthy" or service != "autostopcrm":
            return None
        if not re.fullmatch("[a-f0-9]{64}", container) or not re.fullmatch("[a-f0-9]{40}", revision):
            return None
        if json.loads(bindings) != [{"HostIp": "127.0.0.1", "HostPort": "8001"}]:
            return None
        return container, revision
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _gateway_host_ping(token: str) -> bool:
    # The in-container checker uses its own loopback and credentials. Also verify the actual host route.
    try:
        response = httpx.post(
            DEFAULT_LOCAL_MCP_URL,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "method": "ping", "id": 1},
            timeout=5,
            follow_redirects=False,
            trust_env=False,
        )
        return response.status_code == 200 and response.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    except (httpx.HTTPError, ValueError):
        return False


def _run_gateway_check(
    *,
    crm_path: Path,
    mcp_url: str,
    token: str,
    exhaustive: bool,
    command_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    audit_started = time.monotonic()
    revision = ""
    if not exhaustive and crm_path == DEFAULT_CRM_ROOT and mcp_url == DEFAULT_LOCAL_MCP_URL:
        runtime = _gateway_runtime(command_runner)
        if runtime is None:
            return _failed_check("crm_gateway_runtime_unverified")
        container, revision = runtime
        command = [*_LOCAL_DOCKER, "exec", container, "python", "-B", "/app/scripts/check_agent_gateway_v2.py"]
        mcp_url = "http://127.0.0.1:41831/mcp"
        environment = {"PATH": os.defpath}
    else:
        python = crm_path / ".venv" / "bin" / "python"
        script = crm_path / "scripts" / "check_agent_gateway_v2.py"
        if not python.is_file() or not script.is_file():
            return _failed_check("crm_gateway_checker_missing")
        command = [str(python), str(script)]
        environment = dict(os.environ)
        environment["MINIMAL_KANBAN_MCP_BEARER_TOKEN"] = token
    command.extend(["--mcp-url", mcp_url, "--require-web", "--require-store"])
    if exhaustive:
        command.append("--exhaustive")
    last_result = _failed_check("crm_gateway_check_failed")
    for attempt in (1, 2):
        if revision and not _gateway_host_ping(token):
            last_result = _failed_check("crm_gateway_local_ping_failed")
            continue
        try:
            completed = command_runner(
                command,
                cwd=None if revision else crm_path,
                env=environment,
                capture_output=True,
                text=True,
                timeout=180 if exhaustive else 90,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            last_result = _failed_check("crm_gateway_checker_failed_to_run")
        else:
            last_result = _gateway_result(completed)
        if last_result.get("ok"):
            last_result["attempts"] = attempt
            last_result["recovered_after_retry"] = attempt > 1
            if attempt > 1:
                last_result["warnings"] = ["crm_gateway_check_recovered_after_retry"]
            break
    if revision:
        last_result["revision"] = revision
    last_result["duration_ms"] = round((time.monotonic() - audit_started) * 1000)
    last_result.setdefault("attempts", 2)
    last_result.setdefault("recovered_after_retry", False)
    return last_result


def _gateway_result(completed: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        payload = json.loads(completed.stdout)
        if not isinstance(payload, dict):
            raise ValueError("gateway output must be an object")
        failures = payload.get("failed_invocations")
        if failures is not None and not isinstance(failures, list):
            raise ValueError("failed invocations must be a list")
    except (TypeError, ValueError):
        last_result = {
            **_failed_check("crm_gateway_checker_invalid_output"),
            "exit_code": completed.returncode,
        }
    else:
        safe_checks = payload.get("checks")
        if not isinstance(safe_checks, dict):
            safe_checks = {}
        safe_metrics = payload.get("metrics")
        if not isinstance(safe_metrics, dict):
            safe_metrics = {}
        failed_invocations = [str(item) for item in payload.get("failed_invocations") or []]
        ok = completed.returncode == 0 and payload.get("ok") is True
        last_result = {
            "ok": ok,
            "status": "healthy" if ok else "failed",
            "exit_code": completed.returncode,
            "checks": {str(name): bool(value) for name, value in safe_checks.items()},
            "metrics": {
                str(name): value
                for name, value in safe_metrics.items()
                if isinstance(value, (int, float, bool)) and not isinstance(value, str)
            },
            "failed_invocations": failed_invocations,
            "data_included": False,
        }
        if not ok:
            error_code = _gateway_checker_error_code(
                payload,
                returncode=completed.returncode,
                failed_invocations=failed_invocations,
            )
            last_result["error"] = error_code
            last_result["warnings"] = [error_code]
    return last_result


def _gateway_checker_error_code(
    payload: dict[str, Any],
    *,
    returncode: int,
    failed_invocations: list[str],
) -> str:
    error = str(payload.get("error") or "").strip().casefold()
    if error.startswith("token environment variable is missing"):
        return "crm_gateway_checker_token_environment_missing"
    if failed_invocations:
        return "crm_gateway_tool_invocation_failed"
    if returncode != 0 and not payload.get("checks"):
        return "crm_gateway_checker_reported_failure"
    return "crm_gateway_check_failed"


def _read_env_value(path: Path, key: str) -> str:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return ""
    prefix = f"{key}="
    for line in lines:
        if not line.startswith(prefix):
            continue
        value = line[len(prefix) :].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        return value
    return ""


def _failed_check(error: str) -> dict[str, Any]:
    return {"ok": False, "status": "failed", "error": error, "warnings": [error]}


__all__ = [
    "GMAIL_PROOF_FORMAT",
    "INTEGRATION_AUDIT_FORMAT",
    "audit_docs_runtime_contract",
    "audit_gmail_connector",
    "build_integration_audit",
]
