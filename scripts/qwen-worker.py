#!/usr/bin/env python3
"""Local Codex executor for owner-initiated Manager work on MNG1."""

import argparse
import contextlib
import fcntl
import http.client
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = Path.home() / ".local/state/autostop-manager/qwen"
MODEL = "qwen4-35b-a3b-uncensored-q6"
PORT = 28083
IDLE, LIMIT = 180, 1200
TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")


def save(path, value):
    temp = path.with_suffix(".tmp-" + uuid.uuid4().hex)
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.replace(path)


def read(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


@contextlib.contextmanager
def lock(name, wait=False):
    with (STATE / name).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def probe():
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=0.85)
    try:
        conn.request("GET", "/v1/status")
        response = conn.getresponse()
        if response.status != 200:
            return "offline"
        info = json.loads(response.read())
        if not info["loaded"] or info["model"] != MODEL or info["context"]["max_positions"] < 147456:
            return "model_unavailable"
        return "busy" if info["activity"]["in_flight"] else "ready"
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return "offline"
    finally:
        conn.close()


def available():
    if (STATE / "disabled").exists():
        return "disabled"
    if read(STATE / "retry", 0) > time.time():
        return "cooldown"
    result = queue.Queue()
    threading.Thread(target=lambda: result.put(probe()), daemon=True).start()
    try:
        status = result.get(timeout=0.9)
    except queue.Empty:
        status = "offline"
    if status in ("offline", "model_unavailable"):
        save(STATE / "retry", time.time() + 300)
    return status


def records(entry=None):
    path = STATE / "history.json"
    with lock("journal.lock", True):
        rows = read(path, [])
        active = [r for r in rows if r["time"] > time.time() - 30 * 86400]
        if entry:
            active.append(entry)
        if entry or len(active) != len(rows):
            save(path, active)
        return active


def profile(home, crm, manager):
    servers = tomllib.loads((ROOT / ".codex/config.toml").read_text())["mcp_servers"]
    config = f"""model = "{MODEL}"
model_provider = "stratalocal"
model_context_window = 147456
model_auto_compact_token_limit = 115000
project_doc_max_bytes = 65536
[model_providers.stratalocal]
name = "Strata"
base_url = "http://127.0.0.1:{PORT}/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
"""
    for name in ("autostopmanager", "autostopcrm"):
        server = servers[name]
        enabled = server.get("enabled", True) and (manager if name == "autostopmanager" else crm)
        config += f"\n[mcp_servers.{name}]\nurl = {json.dumps(server['url'])}\nenabled = {str(enabled).lower()}\n"
        config += f"tool_timeout_sec = {server.get('tool_timeout_sec', 60)}\n"
    (home / "config.toml").write_text(config)


def collect(pipe, events):
    for line in pipe:
        try:
            events.put(json.loads(line))
        except ValueError:
            continue
    events.put(None)


def process_event(event, report, result):
    kind = event.get("type")
    item = event.get("item", {})
    if kind == "item.started" and item.get("type") in ("command_execution", "mcp_tool_call", "file_change"):
        report["started"] += 1
    if kind == "item.completed":
        if item["type"] == "agent_message":
            report["summary"] = item["text"][:4000]
        elif item["type"] in ("command_execution", "mcp_tool_call", "file_change"):
            report["tools"] += 1
            if item["type"] == "command_execution" and item.get("exit_code") != 0:
                output = str(item.get("aggregated_output", "")).lower()
                if any(
                    marker in output
                    for marker in (
                        "blocked by policy",
                        "bwrap: creating new namespace failed",
                        "bwrap: setting up uid map",
                    )
                ):
                    return "sandbox"
            if item["type"] == "mcp_tool_call":
                report["mcp"].append([item.get("tool"), item.get("status")])
    if kind == "turn.completed":
        for key in TOKENS:
            report[key] += (event.get("usage") or {}).get(key, 0)
        result = "completed"
    if kind in ("turn.failed", "error"):
        error = str(event).lower()
        if "context" in error:
            result = "context"
        elif any(s in error for s in ("connect", "stream", "transport")):
            result = "transport"
    return result


def monitor(proc, report, deadline):
    events = queue.Queue()
    threading.Thread(target=collect, args=(proc.stdout, events), daemon=True).start()
    result = "failed"
    last = time.monotonic()
    while True:
        remaining = min(deadline, last + IDLE) - time.monotonic()
        if remaining <= 0:
            return "timeout"
        try:
            event = events.get(timeout=min(remaining, 30))
        except queue.Empty:
            if time.monotonic() >= deadline:
                return "timeout"
            health = probe()
            if health in ("offline", "model_unavailable"):
                return "transport"
            if health == "busy":
                last = time.monotonic()
            continue
        if event is None:
            break
        last = time.monotonic()
        result = process_event(event, report, result)
        if result == "sandbox":
            return result
    if proc.wait(timeout=max(0.1, min(IDLE, deadline - time.monotonic()))) and result == "completed":
        return "failed"
    if result == "completed" and not report.get("summary"):
        return "empty"
    return result


def execute(task, args, report):
    deadline = time.monotonic() + LIMIT
    with tempfile.TemporaryDirectory(dir=STATE) as folder:
        home = Path(folder)
        profile(home, args.crm, args.manager)
        env = {
            "PATH": os.environ["PATH"],
            "HOME": folder,
            "CODEX_HOME": folder,
            "LANG": "C.UTF-8",
            "MANAGER_QWEN_CHILD": "1",
        }
        mode = "workspace-write" if args.write else "read-only"
        cmd = ["codex", "exec", "--ephemeral", "--json", "--sandbox", mode, "--skip-git-repo-check"]
        for name, allowed in (("autostopmanager", args.manager), ("autostopcrm", args.crm)):
            if not allowed:
                cmd.extend(["-c", f"mcp_servers.{name}.enabled=false"])
        cmd.append("-")
        prefix = (
            "Ты исполнитель Qwen Manager. Не делегируй, не запускай codex или qwen-worker. "
            "Соблюдай границы поручения. В конце кратко укажи результат, файлы и проверки.\n"
        )
        for attempt in range(2):
            with tempfile.TemporaryFile() as prompt:
                prompt.write((prefix + task).encode())
                prompt.seek(0)
                with subprocess.Popen(
                    cmd,
                    cwd=ROOT,
                    env=env,
                    stdin=prompt,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                ) as proc:
                    try:
                        result = monitor(proc, report, deadline)
                    finally:
                        if proc.poll() is None:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(proc.pid, signal.SIGKILL)
            if result != "context" or report["tools"] or report["started"] or attempt:
                return result
            # Keep the complete assignment and remove only explicitly optional context.
            if "\n---OPTIONAL---\n" not in task:
                return result
            task = task.split("\n---OPTIONAL---\n", 1)[0]
    return "context"


def run(args):
    task = sys.stdin.read().strip()
    if not task or not args.owner:
        return {"status": "owner_task_required"}
    if args.write and (not (ROOT / ".git").exists() or (ROOT / "REVISION").exists()):
        return {"status": "source_worktree_required"}
    start = time.monotonic()
    report = dict(
        time=int(time.time()), id=uuid.uuid4().hex[:10], tools=0, started=0, mcp=[], **dict.fromkeys(TOKENS, 0)
    )
    with lock("slot") as acquired:
        status = available() if acquired else "busy"
        if status == "ready":
            save(
                STATE / "current",
                {"id": report["id"], "time": report["time"], "mode": "write" if args.write else "read"},
            )
            try:
                status = execute(task, args, report)
            except subprocess.TimeoutExpired:
                status = "timeout"
            except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                status = "failed"
            finally:
                (STATE / "current").unlink(missing_ok=True)
            if status == "transport":
                save(STATE / "retry", time.time() + 300)
    report.update(
        status=status,
        seconds=round(time.monotonic() - start, 2),
        fallback=status != "completed" and not args.local_only,
    )
    records({k: v for k, v in report.items() if k not in ("summary", "mcp")})
    return report


def dispatch(args):
    action = args.action
    if action == "run":
        return run(args)
    if action in ("history", "stats"):
        rows = records()
        if action == "history":
            return rows[-20:]
        return dict(
            total=len(rows),
            completed=sum(r["status"] == "completed" for r in rows),
            **{k: sum(r[k] for r in rows) for k in (*TOKENS, "fallback", "seconds")},
        )
    if action == "disable":
        (STATE / "disabled").touch()
    if action == "enable":
        for flag in ("disabled", "retry"):
            (STATE / flag).unlink(missing_ok=True)
    with lock("slot") as acquired:
        return {
            "status": available() if acquired else "busy",
            "model": MODEL,
            "port": PORT,
            "current": None if acquired else read(STATE / "current", None),
            "retry_at": read(STATE / "retry", None),
        }


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    if os.getenv("MANAGER_QWEN_CHILD") or (
        Path.home().parent.name == "qwen" and Path.home().parent.parent.name == "autostop-manager"
    ):
        return 3
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["run", "status", "history", "stats", "enable", "disable"])
    for option in ("owner", "manager", "crm", "write", "local-only"):
        parser.add_argument("--" + option, action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = dispatch(args)
    print(json.dumps(result, ensure_ascii=False))
    return int(args.action == "run" and result["status"] != "completed")


if __name__ == "__main__":
    sys.exit(main())
