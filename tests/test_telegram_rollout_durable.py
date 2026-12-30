"""Check duty and rollback behavior with disposable service and bridge mocks."""

import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys

import pytest

from telegram_duty_fakes import duty_fixture

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("alias_state", ["missing", "outside-runtime-root"])
def test_existing_work_release_requires_previous_runtime_before_side_effects(tmp_path, alias_state):
    release_root = tmp_path / "opt/autostop-work-telegram-releases"
    previous_release = release_root / "previous"
    previous_release.mkdir(parents=True)
    current = release_root / "current"
    current.symlink_to(previous_release)
    runtime_root = tmp_path / "opt/autostop-work-telegram-runtimes"
    runtime_root.mkdir()
    venv = tmp_path / "opt/autostop-work-telegram-venv"
    outside = tmp_path / "outside-venv"
    if alias_state == "outside-runtime-root":
        outside.mkdir()
        venv.symlink_to(outside)

    lock = tmp_path / "run/autostop-work-telegram-control.lock"
    lock.parent.mkdir()
    log = tmp_path / "calls.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    unexpected = '#!/bin/sh\nprintf "%s\\n" "${0##*/}" >> "$FAKE_LOG"\nexit 1\n'
    for name in ("git", "install", "sudo"):
        fake = fake_bin / name
        fake.write_text(unexpected)
        fake.chmod(0o755)
    flock = fake_bin / "flock"
    flock.write_text(unexpected.replace("exit 1", "exit 0"))
    flock.chmod(0o755)
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  "show --property=LoadState --value "*) echo loaded; exit 0;;\n'
        '  "show --property=ActiveState --value "*) echo active; exit 0;;\n'
        '  "show --property=UnitFileState --value "*) echo enabled; exit 0;;\n'
        "esac\n" + unexpected.split("\n", 1)[1]
    )
    systemctl.chmod(0o755)

    script = tmp_path / "scripts/deploy_telegram_bridge.sh"
    script.parent.mkdir()
    group_helper = script.with_name("ensure-automation-group.sh")
    group_helper.write_text(unexpected)
    group_helper.chmod(0o755)
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    for prefix in ("/opt/", "/etc/", "/run/", "/var/lib/", "/usr/local/sbin/"):
        source = source.replace(prefix, f"{tmp_path}{prefix}")
    root_check = 'if [[ "${EUID}" -ne 0 ]]; then'
    assert root_check in source
    script.write_text(source.replace(root_check, "if [[ 0 -ne 0 ]]; then"))

    result = subprocess.run(
        ["bash", str(script), "--account", "work", "--no-start"],
        env={"PATH": f"{fake_bin}:/usr/bin:/bin", "FAKE_LOG": str(log)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1, result.stderr
    assert "existing work Telegram release requires a valid previous runtime venv alias" in result.stderr
    assert not log.exists() and not lock.exists()
    assert set(release_root.iterdir()) == {current, previous_release}
    assert current.resolve(strict=True) == previous_release
    if alias_state == "outside-runtime-root":
        assert venv.resolve(strict=True) == outside
    else:
        assert not venv.exists() and not venv.is_symlink()


@pytest.mark.parametrize("executable", ["python", "python3.12"])
def test_work_bridge_ready_uses_release_not_cwd_after_sudo_environment_reset(tmp_path, executable):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    functions = re.findall(
        r"(?ms)^(?:work_bridge_status|work_bridge_ready_from_status|bridge_ready)\(\) \{\n.*?^\}", source
    )
    assert len(functions) == 3
    release = tmp_path / "release"
    package = release / "autostop_manager"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "telegram_bridge.py").write_text(
        'print(\'{"authorized":true,"transport_ready":true,"inbound_enabled":true}\')\n'
    )
    hostile = tmp_path / "cwd"
    shadow = hostile / "autostop_manager"
    shadow.mkdir(parents=True)
    (shadow / "__init__.py").write_text("")
    marker = tmp_path / "unsafe-import"
    (shadow / "telegram_bridge.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(1)\n"
    )
    venv_python = tmp_path / "venv" / "bin" / executable
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    venv_python.chmod(0o755)
    shell = (
        "systemctl() { return 0; };\n"
        'sudo() { shift 2; /usr/bin/env -i PATH="$PATH" "$@"; };\n' + "\n".join(functions) + "\nbridge_ready\n"
    )
    result = subprocess.run(
        ["bash", "-c", shell],
        cwd=hostile,
        env={
            **os.environ,
            "account": "work",
            "service_unit": "fake.service",
            "service_user": "fake-user",
            "current_link": str(release),
            "venv_root": str(venv_python.parents[1]),
            "work_python": str(venv_python),
            "work_inbound_expected": "1",
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert not (package / "__pycache__").exists()


@pytest.mark.parametrize("executable", ["python", "python3.12"])
def test_release_activation_leaves_the_candidate_tree_unchanged(tmp_path, executable):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    function = re.search(r"(?ms)^start_candidate_work_bridge\(\) \{\n.*?^\}", source)
    assert function
    package = tmp_path / "candidate/autostop_manager"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "telegram_bridge.py").write_text(
        "import os, sys, pathlib\n"
        "assert 'release-activate' in sys.argv\n"
        "pathlib.Path(os.environ['ACTIVATED']).touch()\n"
    )
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / executable).symlink_to(sys.executable)
    marker = tmp_path / "activated"
    shell = """
systemctl() { return 0; }
work_bridge_status() { echo ready; }
candidate_work_bridge_ready() { test -f "$ACTIVATED"; }
work_bridge_prepared() { return 0; }
candidate_owns_work_bridge() { return 0; }
sleep() { :; }
"""
    result = subprocess.run(
        ["bash", "-c", shell + function[0] + "\nstart_candidate_work_bridge"],
        env={
            "PATH": os.environ["PATH"],
            "ACTIVATED": str(marker),
            "release_dir": str(package.parent),
            "venv_root": str(venv),
            "work_python": str(venv / "bin" / executable),
            "service_unit": "synthetic.service",
        },
        capture_output=True,
        text=True,
        timeout=12,
    )
    assert result.returncode == 0 and marker.exists(), result.stderr
    assert not (package / "__pycache__").exists()


def test_durable_enable_keeps_intake_when_execution_is_held(tmp_path):
    script, env, _, _, log = duty_fixture(
        tmp_path,
        {
            "ok": True,
            "enabled": False,
            "connected": True,
            "ready": False,
            "retention": "durable_refs",
            "recovery_state": "held",
            "execution_state": "held",
            "needs_review": 1,
        },
    )
    source = tmp_path / "releases/revision/autostop_manager"
    source.mkdir()
    (source / "telegram_inbox.py").write_text("")
    bridge = tmp_path / "bin/bridge-python"
    bridge.write_text(
        '#!/bin/sh\nif [ "$1" = -m ] && [ "$2" = autostop_manager.telegram_bridge ]; then\n'
        '  printf "%s\\n" "$*" >> "$FAKE_LOG"\n'
        "  printf '%s\\n' '{\"ok\":true}'\n"
        "else\n  exec " + shlex.quote(sys.executable) + ' "$@"\nfi\n'
    )
    bridge.chmod(0o755)
    script.write_text(script.read_text().replace(f'venv_python="{sys.executable}"', f'venv_python="{bridge}"'))
    status = json.loads(env["BRIDGE_STATE"])
    status["retention"] = "durable_refs"
    env["BRIDGE_STATE"] = json.dumps(status)
    result = subprocess.run(["bash", str(script), "--enable"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "retention=durable_refs" in result.stdout
    calls = log.read_text()
    assert "duty-set --enabled" in calls
    assert "restart" not in calls and "stop " not in calls


@pytest.mark.parametrize("failure", ["pause_unknown", "media_stop"])
def test_duty_disable_does_not_replay_partial_changes(tmp_path, failure):
    script, env, monitor, _, log = duty_fixture(
        tmp_path, {"ok": True, "enabled": False, "ready": False, "execution_state": "held"}
    )
    package = tmp_path / "releases/revision/autostop_manager"
    package.mkdir()
    (package / "telegram_inbox.py").write_text("")
    bridge = tmp_path / "bin/bridge-python"
    bridge.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  '-m autostop_manager.telegram_bridge --account work duty-set --disabled')\n"
        "    printf 'duty-close\\n' >> \"$FAKE_LOG\";;\n"
        "  *) exec " + shlex.quote(sys.executable) + ' "$@";;\nesac\n'
    )
    bridge.chmod(0o755)
    script.write_text(script.read_text().replace(f'venv_python="{sys.executable}"', f'venv_python="{bridge}"'))
    (tmp_path / "bin/wake-python").write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '*" pause") printf "pause\\n" >> "$FAKE_LOG"; [ "$FAILURE" != pause_unknown ];;\n'
        '*) printf "%s\\n" "$WAKE_STATE";;\nesac\n'
    )
    (tmp_path / "bin/sudo").write_text(
        '#!/bin/sh\ninbound=true\nif grep -qx duty-close "$FAKE_LOG"; then inbound=false; fi\n'
        'printf \'{"ok":true,"transport_ready":true,"inbound_enabled":%s}\\n\' "$inbound"\n'
    )
    (tmp_path / "bin/systemctl").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_LOG"\n'
        'case "$*" in\n'
        '  "is-active --quiet autostop-codex-wake.service") [ ! -f "$FAKE_WAKE_DISABLED" ];;\n'
        '  "disable --now autostop-codex-wake.service") touch "$FAKE_WAKE_DISABLED";;\n'
        '  show*) printf "loaded\\n";;\n'
        '  list-units*) printf "autostop-work-telegram-media-fixture.service loaded active running\\n";;\n'
        '  stop*) [ "$FAILURE" != media_stop ];;\n'
        "esac\n"
    )
    env.update(FAILURE=failure, FAKE_WAKE_DISABLED=str(tmp_path / "wake-disabled"))
    result = subprocess.run(["bash", str(script), "--disable"], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "work_telegram_duty_disable_failed=true" in result.stderr
    assert "work_telegram_duty=disabled" not in result.stdout
    calls = log.read_text().splitlines()
    assert calls.count("duty-close") == calls.count("pause") == 1
    assert calls.count("restart autostop-work-telegram.service") == int(failure == "media_stop")
    assert calls.count("stop autostop-work-telegram-media-fixture.service") == int(failure == "media_stop")
    assert monitor.exists() is (failure == "pause_unknown")

    status = subprocess.run(["bash", str(script), "--status"], env=env, capture_output=True, text=True, timeout=10)
    assert status.returncode == 0, status.stderr
    report = json.loads(status.stdout)
    assert report["transport_ready"] is True and report["inbound_enabled"] is False
    assert report["wake_active"] is (failure == "pause_unknown")
    assert report["execution_state"] == ("held" if failure == "pause_unknown" else "unavailable")
    assert all(call.startswith("is-active ") for call in log.read_text().splitlines()[len(calls) :])


def test_rollback_refuses_ram_only_release_before_stopping_current_bridge(tmp_path):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    match = re.search(r"(?ms)^rollback\(\) \{\n.*?^\}", source)
    assert match is not None
    database = tmp_path / "inbound.sqlite3"
    database.write_text("")
    old = tmp_path / "old"
    old.mkdir()
    function = match[0].replace("/var/lib/autostop-work-telegram/inbound.sqlite3", str(database))
    helper = re.search(r"(?ms)^durable_inbox_compatible\(\) \{\n.*?^\}", source)
    assert helper is not None
    shell = (
        "systemctl() { echo unexpected_service_mutation; };\n"
        + helper[0].replace("/var/lib/autostop-work-telegram/inbound.sqlite3", str(database))
        + "\n"
        + function
        + "\nrollback\n"
    )
    result = subprocess.run(
        ["bash", "-c", shell],
        env={**os.environ, "account": "work", "previous_release": str(old), "service_unit": "fake.service"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "durable_inbox_rollback_incompatible=true" in result.stderr
    assert "unexpected_service_mutation" not in result.stdout


@pytest.mark.parametrize(("schema_version", "supported_result"), [("2", 0), ("02", 1)])
def test_durable_compatibility_uses_canonical_schema_without_caller_imports(tmp_path, schema_version, supported_result):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    helper = re.search(r"(?ms)^durable_inbox_compatible\(\) \{\n.*?^\}", source)
    assert helper is not None
    database = tmp_path / "inbound.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        connection.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (schema_version,))
    package = tmp_path / "candidate/autostop_manager"
    package.mkdir(parents=True)
    module = package / "telegram_inbox.py"
    hostile = tmp_path / "cwd"
    hostile.mkdir()
    clean = tmp_path / "clean"
    clean.mkdir()
    marker = tmp_path / "unsafe-import"
    (hostile / "ast.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(0)\n")
    shell = helper[0].replace("/var/lib/autostop-work-telegram/inbound.sqlite3", str(database))
    for cwd, pythonpath in ((hostile, ""), (clean, str(hostile))):
        env = {**os.environ, "PYTHONPATH": pythonpath}
        env.pop("PYTHONSAFEPATH", None)
        for versions, expected in (((1, 2), supported_result), ((1,), 1)):
            module.write_text(f"SUPPORTED_INBOX_SCHEMA_VERSIONS = {versions!r}\n")
            result = subprocess.run(
                ["bash", "-c", shell + '\ndurable_inbox_compatible "$1"\n', "test", str(package.parent)],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert result.returncode == expected, result.stderr
            assert not marker.exists()
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        assert (
            connection.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0] == schema_version
        )


def test_rollback_checks_registry_version_before_mutating_a_durable_pair(tmp_path):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    helper = re.search(r"(?ms)^durable_inbox_compatible\(\) \{\n.*?^\}", source)
    rollback = re.search(r"(?ms)^rollback\(\) \{\n.*?^\}", source)
    assert helper is not None and rollback is not None
    database = tmp_path / "inbound.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        connection.execute("INSERT INTO metadata VALUES ('schema_version','2')")
        connection.execute("INSERT INTO metadata VALUES ('execution_paused','1')")
    old = tmp_path / "old"
    package = old / "autostop_manager"
    package.mkdir(parents=True)
    module = package / "telegram_inbox.py"
    helper_body = helper[0].replace("/var/lib/autostop-work-telegram/inbound.sqlite3", str(database))
    shell = (
        "systemctl() { echo service_mutation; };\n"
        "restore_previous_release_assets() { echo assets_restored; };\n"
        "bridge_ready() { return 0; };\n" + helper_body + "\n" + rollback[0] + "\nrollback\n"
    )
    environment = {**os.environ, "account": "work", "previous_release": str(old), "service_unit": "fake.service"}
    for contract in ("# historical durable module, no version contract\n", "SUPPORTED_INBOX_SCHEMA_VERSIONS = (1,)\n"):
        module.write_text(contract)
        rejected = subprocess.run(["bash", "-c", shell], env=environment, capture_output=True, text=True)
        assert rejected.returncode == 1
        assert "durable_inbox_rollback_incompatible=true" in rejected.stderr
        assert "service_mutation" not in rejected.stdout and "assets_restored" not in rejected.stdout
    module.write_text("SUPPORTED_INBOX_SCHEMA_VERSIONS = (1, 2)\n")
    accepted = subprocess.run(["bash", "-c", shell], env=environment, capture_output=True, text=True)
    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stdout.count("service_mutation") == 2 and "assets_restored" in accepted.stdout
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT value FROM metadata WHERE key='execution_paused'").fetchone()[0] == "1"


def test_status_sanitizes_non_string_execution_states(tmp_path):
    script, env, *_ = duty_fixture(tmp_path, {"ok": True, "execution_state": [], "recovery_state": {}})
    result = subprocess.run(["bash", str(script), "--status"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["execution_state"] == "unavailable"


def test_explicit_downgrade_is_rejected_before_current_service_stops(tmp_path):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    helper = re.search(r"(?ms)^durable_inbox_compatible\(\) \{\n.*?^\}", source)
    prestart = re.search(r"(?ms)^transcription_runtime_ready\(\) \{\n.*?^\}\n(.*?)^prestart_error=", source)
    assert helper is not None and prestart is not None
    assert 'systemctl stop "${service_unit}"' in prestart[1]
    database = tmp_path / "inbound.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        connection.execute("INSERT INTO metadata VALUES ('schema_version','2')")
    candidate = tmp_path / "candidate/autostop_manager"
    candidate.mkdir(parents=True)
    (candidate / "telegram_inbox.py").write_text("SUPPORTED_INBOX_SCHEMA_VERSIONS = (1,)\n")
    shell = (
        "set -eu\n"
        "systemctl() { echo unexpected_service_mutation; return 1; };\n"
        "recover_work_release_activation() { return 0; };\n"
        "backup_initial_release_assets() { return 0; };\n"
        "sync() { return 0; };\n"
        + helper[0].replace("/var/lib/autostop-work-telegram/inbound.sqlite3", str(database))
        + "\n"
        + prestart[1]
    )
    result = subprocess.run(
        ["bash", "-c", shell],
        env={
            **os.environ,
            "account": "work",
            "staging_dir": str(candidate.parent),
            "release_dir": str(tmp_path / "release"),
            "previous_release": "",
            "monitor_env": str(tmp_path / "monitor.env"),
            "work_service_was_active": "1",
            "service_unit": "fake.service",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1 and "durable_inbox_candidate_incompatible=true" in result.stderr
    assert "unexpected_service_mutation" not in result.stdout


@pytest.mark.parametrize("mismatch", ["none", "versioned", "bad_name", "missing", "other", "outside", "symlink"])
def test_reuse_runtime_checks_both_effective_paths_before_stop(tmp_path, mismatch):
    source = (ROOT / "scripts/deploy_telegram_bridge.sh").read_text()
    assert source.index("! check_shared_work_runtime") < source.index('if ! systemctl stop "${service_unit}"')
    shared = "\n".join(
        re.search(rf"(?ms)^{name}\(\) \{{\n.*?^\}}", source).group()
        for name in ("shared_work_python", "prepare_work_runtime_candidate", "check_shared_work_runtime")
    )
    shared = shared.replace("/opt/autostop-manager-cold-releases", str(tmp_path / "cold"))
    executable = {"versioned": "python3.12", "bad_name": "python3x12"}.get(mismatch, "python")
    python = tmp_path / "cold" / ("a" * 40) / "venv/bin" / executable
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    wake = python
    if mismatch == "missing":
        python.unlink()
    elif mismatch == "other":
        wake = tmp_path / "alternate"
    elif mismatch == "outside":
        python = wake = Path(sys.executable)
    elif mismatch == "symlink":
        actual = tmp_path / "target"
        python.parents[1].rename(actual)
        python.parents[1].symlink_to(actual)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "work-telegram-python.sh").write_text(
        'if [[ "$1" = "wake" ]]; then echo "$WAKE"; else echo "$BRIDGE"; fi\n'
    )
    checks = """
set -eu
account=work
reuse_runtime=1
previous_release="$SOURCE_DIR"
unit_path="$SOURCE_DIR/scripts/work-telegram-python.sh"
service_user=synthetic
staging_dir="$SOURCE_DIR"
sudo() { test "$5" = "$BRIDGE"; }
prepare_work_runtime_candidate
test "$venv_root/bin" = "${BRIDGE%/*}"
check_shared_work_runtime
echo "$work_python"
"""
    result = subprocess.run(
        ["bash", "-c", shared + checks],
        env={"SOURCE_DIR": str(tmp_path), "BRIDGE": str(python), "WAKE": str(wake), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=5,
    )
    accepted = mismatch in {"none", "versioned"}
    assert (result.returncode == 0) == accepted
    if accepted:
        assert result.stdout.strip() == str(python)
