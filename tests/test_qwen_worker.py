import importlib.util
import io
import json
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def worker(tmp_path, monkeypatch):
    if sys.platform != "linux":
        pytest.skip("MNG1 uses Linux flock")
    spec = importlib.util.spec_from_file_location("worker", Path(__file__).parents[1] / "scripts/qwen-worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE = tmp_path
    monkeypatch.setattr(sys, "stdin", io.StringIO("private test input"))
    return module


def args(**kw):
    return SimpleNamespace(
        **({"action": "run", "owner": True, "crm": False, "manager": False, "write": False, "local_only": False} | kw)
    )


def test_offline_cooldown_and_resume(worker):
    worker.probe = lambda: "offline"
    assert worker.run(args())["fallback"]
    worker.probe = lambda: "ready"
    assert worker.available() == "cooldown"
    assert worker.dispatch(args(action="enable"))["status"] == "ready"
    assert worker.dispatch(args(action="disable"))["status"] == "disabled"
    assert worker.dispatch(args(action="stats"))["fallback"] == 1


def test_slot_and_local_only(worker):
    with worker.lock("slot"):
        result = worker.run(args(local_only=True))
    assert result["status"] == "busy"
    assert not result["fallback"]
    assert not (worker.STATE / "retry").exists()


def test_guard(worker, monkeypatch):
    assert worker.run(args(owner=False))["status"] == "owner_task_required"
    monkeypatch.setenv("MANAGER_QWEN_CHILD", "1")
    assert worker.main() == 3


def test_profile(worker):
    worker.profile(worker.STATE, False, True)
    config = tomllib.loads((worker.STATE / "config.toml").read_text())
    assert config["mcp_servers"]["autostopmanager"]["enabled"]
    assert not config["mcp_servers"]["autostopcrm"]["enabled"]
    assert config["model_context_window"] == 147456
    assert config["model_providers"]["stratalocal"]["base_url"] == "http://127.0.0.1:28083/v1"


def test_timeout(worker):
    assert worker.monitor(SimpleNamespace(stdout=[]), {}, time.monotonic() - 1) == "timeout"


def test_transport_and_redaction(worker):
    worker.probe = lambda: "ready"
    worker.execute = lambda task, opts, report: report.update(summary=task) or "transport"
    assert worker.run(args())["fallback"]
    assert worker.available() == "cooldown"
    assert "private" not in json.dumps(worker.records())
    assert not (worker.STATE / "current").exists()


def test_history_expiry(worker):
    worker.records({"time": 0})
    assert worker.records() == []


@pytest.mark.parametrize("state", ["busy", "model_unavailable"])
def test_no_attempt(worker, state):
    worker.probe = lambda: state
    assert worker.run(args())["status"] == state
    assert (worker.STATE / "retry").exists() == (state != "busy")


def test_events_and_usage(worker):
    lines = [
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "tool": "normalize_labor_time", "status": "completed"},
        },
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": {"input_tokens": 321}},
    ]
    proc = SimpleNamespace(stdout=list(map(json.dumps, lines)), wait=lambda timeout: 0)
    report = {"tools": 0, "mcp": [], **dict.fromkeys(worker.TOKENS, 0)}
    assert worker.monitor(proc, report, time.monotonic() + 1) == "completed"
    assert report["input_tokens"] == 321
    assert report["mcp"] == [["normalize_labor_time", "completed"]]


def test_policy_block_stops_loop(worker):
    item = {"type": "command_execution", "exit_code": 1, "aggregated_output": "blocked by policy"}
    proc = SimpleNamespace(stdout=[json.dumps({"type": "item.completed", "item": item})])
    assert worker.monitor(proc, {"tools": 0}, time.monotonic() + 1) == "sandbox"


def test_snapshot_no_write(worker, tmp_path):
    worker.ROOT = tmp_path
    (tmp_path / "REVISION").touch()
    (tmp_path / ".git").touch()
    assert worker.run(args(write=True))["status"] == "source_worktree_required"
