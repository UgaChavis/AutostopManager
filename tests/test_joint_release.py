import hashlib
import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "joint_release", Path(__file__).parents[1] / "scripts" / "autostop-joint-release.py"
)
joint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(joint)

ID = "12345678-1234-4234-8234-123456789abc"
OLD = "1" * 40
MANAGER = "2" * 40
STORE = "3" * 40
CRM = "4" * 40
STORE_OLD = "5" * 40
OLD_IMAGE = "sha256:" + "6" * 64
NEW_IMAGE = "sha256:" + "7" * 64
CRM_IMAGE = "sha256:" + "8" * 64
NEXT_CRM = "9" * 40
NEXT_CRM_IMAGE = "sha256:" + "a" * 64


def backup(path, artifacts):
    path.mkdir(mode=0o700)
    lines = []
    for name, value in artifacts.items():
        file = path / name
        file.write_text(value, encoding="utf-8")
        file.chmod(0o600)
        lines.append(f"{hashlib.sha256(value.encode()).hexdigest()}  {name}\n")
    (path / "SHA256SUMS").write_text("".join(lines), encoding="ascii")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(joint, "available_kib", lambda: 500000)
    root = tmp_path / "coordinator"
    root.mkdir(mode=0o700)
    directory = root / ID
    directory.mkdir(mode=0o700)
    host = directory / "host"
    host.write_text('#!/bin/sh\nprintf \'%s\\n\' "$1" >> trace\ntest ! -f "fail-$1"\n')
    host.chmod(0o700)
    store_root = tmp_path / "store"
    store_root.mkdir()
    gate_root = tmp_path / "gates"
    gate_root.mkdir()
    monkeypatch.setattr(joint, "STORE_BACKUPS", store_root)
    monkeypatch.setattr(joint, "STORE_GATES", gate_root)
    paths = {}
    aliases = {}
    for key, variable in (("manager_snapshot", "MANAGER_CURRENT"), ("work_snapshot", "WORK_CURRENT")):
        releases = tmp_path / key
        releases.mkdir()
        for prefix, revision in (("", MANAGER), ("previous_", OLD)):
            snapshot = releases / revision
            snapshot.mkdir()
            (snapshot / "REVISION").write_text(revision + "\n")
            paths[prefix + key] = str(snapshot)
        alias = releases / "current"
        alias.symlink_to(paths["previous_" + key])
        aliases[key] = alias
        monkeypatch.setattr(joint, variable, alias)
    image = [OLD_IMAGE]
    runtime_state = ["running"]

    def identity(name):
        if name == "autostopcrm":
            return [CRM_IMAGE, CRM, runtime_state[0]]
        return [image[0], STORE_OLD if image[0] == OLD_IMAGE else STORE, runtime_state[0]]

    monkeypatch.setattr(joint, "docker_identity", identity)
    plan = {
        "format": "autostop.joint-release.v1",
        "joint_release_id": ID,
        "manager_revision": MANAGER,
        "previous_manager_revision": OLD,
        "store_revision": STORE,
        "previous_store_revision": STORE_OLD,
        "crm_revision": CRM,
        "store_image": NEW_IMAGE,
        "previous_store_image": OLD_IMAGE,
        "crm_image": CRM_IMAGE,
        "expires_at": int(time.time()) + 600,
        "host_sha256": joint.digest(host),
        **paths,
    }
    joint.write_json(directory / "plan.json", plan)
    name = "20261130-080900-" + STORE
    store_backup = store_root / name
    store_artifacts = dict.fromkeys(joint.STORE_ARTIFACTS, "fixture")
    store_artifacts["metadata.env"] = f"incoming_git_sha={STORE}\nprevious_image_id={OLD_IMAGE}\n"
    backup(store_backup, store_artifacts)
    pin = store_backup / ".joint-release-pin"
    pin.write_text(ID + "\n")
    pin.chmod(0o600)

    def run(phase, path=None):
        return joint.execute(root, phase, ID, STORE, None if path is None else str(path))

    def capture(*, verified=True, revision=CRM):
        runtime_state[0] = "exited"
        restore = {
            "crm_revision": revision,
            "crm_restore_verified": True,
            "manager_restore_verified": verified,
            "scheduler_sqlite_verified": True,
            "work_sqlite_verified": True,
            "m2_current_state_verified": True,
        }
        payloads = dict.fromkeys(joint.MANAGER_ARTIFACTS, "test backup")
        payloads["isolated-restore.json"] = json.dumps(restore)
        backup(directory / "backup", payloads)

    def set_runtime(*, previous=False):
        runtime_state[0] = "running"
        prefix = "previous_" if previous else ""
        image[0] = OLD_IMAGE if previous else NEW_IMAGE
        for key, alias in aliases.items():
            alias.unlink()
            alias.symlink_to(paths[prefix + key])

    return directory, store_backup, gate_root / name, run, capture, set_runtime


@pytest.fixture
def replacing_crm(lab, monkeypatch):
    path = lab[0] / "plan.json"
    plan = joint.read_json(path)
    plan.update(
        previous_crm_revision=CRM, previous_crm_image=CRM_IMAGE, crm_revision=NEXT_CRM, crm_image=NEXT_CRM_IMAGE
    )
    joint.write_json(path, plan)
    original = joint.docker_identity
    current = [CRM_IMAGE, CRM]

    def identity(name):
        runtime = original(name)
        return [*current, runtime[2]] if name == "autostopcrm" else runtime

    monkeypatch.setattr(joint, "docker_identity", identity)
    return current


@pytest.mark.parametrize("rollback", [False, True])
def test_crm_switch_checks_both_image_and_revision_before_opening(lab, replacing_crm, rollback):
    directory, store, gate, run, capture, set_runtime = lab
    run("begin")
    capture()
    replacing_crm[0] = NEXT_CRM_IMAGE
    with pytest.raises(joint.ReleaseError, match="crm_writer_not_stopped"):
        run("checkpoint", store)
    replacing_crm[0] = CRM_IMAGE
    run("checkpoint", store)
    run("activate")
    set_runtime()
    for wrong in ([CRM_IMAGE, CRM], [CRM_IMAGE, NEXT_CRM], [NEXT_CRM_IMAGE, CRM]):
        replacing_crm[:] = wrong
        with pytest.raises(joint.ReleaseError, match="crm_identity_mismatch"):
            run("accept", gate)
    replacing_crm[:] = [NEXT_CRM_IMAGE, NEXT_CRM]
    assert run("accept", gate) == "accepted"
    if rollback:
        run("rollback")
        set_runtime(previous=True)
        old_gate = gate.with_name(gate.name + "-rollback")
        with pytest.raises(joint.ReleaseError, match="crm_identity_mismatch"):
            run("rollback-open", old_gate)
        assert not old_gate.exists()
        replacing_crm[:] = [CRM_IMAGE, CRM]
        assert run("rollback-open", old_gate) == "restored"
    else:
        gate.mkdir()
        assert run("opened", gate) == "opened"
    assert (directory / "trace").read_text().splitlines().count("snapshot") == 1


def test_rejects_restore_receipt_for_target_instead_of_source(lab, replacing_crm):
    _directory, store, _gate, run, capture, _set_runtime = lab
    run("begin")
    capture(revision=NEXT_CRM)
    with pytest.raises(joint.ReleaseError, match="manager_restore_unverified"):
        run("checkpoint", store)
    with pytest.raises(joint.ReleaseError, match="phase_out_of_order"):
        run("activate")


@pytest.mark.parametrize(
    "partial",
    [
        {"previous_crm_revision": CRM},
        {"previous_crm_image": CRM_IMAGE},
        {"previous_crm_revision": None, "previous_crm_image": CRM_IMAGE},
        {"previous_crm_revision": CRM, "previous_crm_image": CRM_IMAGE[:-1]},
    ],
)
def test_incomplete_previous_crm_blocks_hold(lab, partial):
    directory, _store, _gate, run, _capture, _set_runtime = lab
    path = directory / "plan.json"
    joint.write_json(path, {**joint.read_json(path), **partial})
    with pytest.raises(joint.ReleaseError, match="previous_crm"):
        run("begin")
    assert not (directory / "trace").exists()
    assert not (directory.parent / "active.json").exists()


def test_checkpoint_accept_and_open(lab):
    directory, store, gate, run, capture, set_runtime = lab
    assert run("begin") == "held"
    assert (directory.parent / "active.json").is_file()
    capture()
    assert run("checkpoint", store) == "checkpointed"
    receipt = joint.read_json(directory / "receipt.json")
    assert [row["action"] for row in receipt["host_actions"]] == ["hold", "snapshot"]
    for observation in receipt["host_actions"]:
        assert observation["available_kib_before"] == observation["available_kib_after"] == 500000
        assert observation["elapsed_ms"] >= 0 and observation["unix_start"] > 0
    assert receipt["store_manifest_sha256"] == joint.digest(store / "SHA256SUMS")
    assert receipt["manager_manifest_sha256"] == joint.digest(directory / "backup/SHA256SUMS")
    assert run("activate") == "activated"
    set_runtime()
    assert run("accept", gate) == "accepted"
    assert not gate.exists()
    with pytest.raises(FileNotFoundError):
        run("opened", gate)
    gate.mkdir()
    with pytest.raises(joint.ReleaseError, match="rollback_after_open"):
        run("rollback")
    assert run("opened", gate) == "opened"
    assert not (directory.parent / "active.json").exists()
    assert (directory / "trace").read_text().splitlines() == ["hold", "snapshot", "activate", "accept", "open"]
    assert run("unresolved") == "opened"


def test_failed_migration_recovers_old_pair_before_reopening(lab):
    directory, store, gate, run, capture, set_runtime = lab
    run("begin")
    capture()
    run("checkpoint", store)
    run("activate")
    set_runtime()
    assert run("rollback") == "rolled_back"
    rollback_gate = gate.with_name(gate.name + "-rollback")
    with pytest.raises(joint.ReleaseError, match="snapshot_binding_mismatch"):
        run("rollback-open", rollback_gate)
    assert not rollback_gate.exists()
    set_runtime(previous=True)
    assert run("rollback-open", rollback_gate) == "restored"
    assert not (directory.parent / "active.json").exists()
    assert rollback_gate.is_dir()
    assert not gate.exists()
    assert (directory / "trace").read_text().splitlines()[-3:] == ["rollback", "check-rollback", "open"]


@pytest.mark.parametrize("damage", ["restore", "store_archive", "pin"])
def test_unverified_point_blocks_activation(lab, damage):
    _directory, store, _gate, run, capture, _set_runtime = lab
    run("begin")
    capture(verified=damage != "restore")
    if damage == "store_archive":
        (store / "database.dump").write_text("changed")
    if damage == "pin":
        (store / ".joint-release-pin").unlink()
    with pytest.raises((joint.ReleaseError, FileNotFoundError)):
        run("checkpoint", store)
    with pytest.raises(joint.ReleaseError, match="phase_out_of_order"):
        run("activate")


def test_partial_hold_is_never_replayed_or_reopened(lab):
    directory, _store, _gate, run, _capture, _set_runtime = lab
    (directory / "fail-hold").touch()
    with pytest.raises(subprocess.CalledProcessError):
        run("begin")
    assert run("unresolved") == "unresolved"
    assert (directory.parent / "active.json").is_file()
    for phase in ("begin", "rollback"):
        with pytest.raises(joint.ReleaseError, match="phase_out_of_order"):
            run(phase)
    assert (directory / "trace").read_text() == "hold\n"


def test_exact_generation_and_approved_host_are_required(lab):
    directory, store, gate, run, capture, set_runtime = lab
    run("begin")
    capture()
    with pytest.raises(joint.ReleaseError, match="store_path_invalid"):
        run("checkpoint", directory / "backup")
    run("checkpoint", store)
    run("activate")
    set_runtime()
    with pytest.raises(joint.ReleaseError, match="candidate_gate_mismatch"):
        run("accept", gate.with_name("20261130-080901-" + STORE))
    (directory / "host").write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(joint.ReleaseError, match="host_driver_changed"):
        run("accept", gate)


def test_running_writers_cannot_be_backed_up(lab):
    directory, store, _gate, run, _capture, _set_runtime = lab
    run("begin")
    with pytest.raises(joint.ReleaseError, match="crm_writer_not_stopped"):
        run("checkpoint", store)
    assert (directory / "trace").read_text() == "hold\n"


def test_recipe_validation_precedes_command_execution(tmp_path):
    host = Path(__file__).parents[1] / "scripts" / "run-joint-release-host.py"
    recipe = {
        name: [["/usr/bin/touch", str(tmp_path / "command-ran")]]
        for name in ("hold", "snapshot", "activate", "accept", "open", "rollback", "check-rollback")
    }
    recipe_path = tmp_path / "host-commands.json"
    plan_path = tmp_path / "plan.json"
    joint.write_json(recipe_path, recipe)
    joint.write_json(plan_path, {"host_commands_sha256": joint.digest(recipe_path)})
    command = ["/usr/bin/python3", "-I", str(host), "hold", str(plan_path)]
    subprocess.run(command, check=True, cwd=tmp_path)
    marker = tmp_path / "command-ran"
    marker.unlink()
    recipe["open"] = [["touch", str(marker)]]
    joint.write_json(recipe_path, recipe)
    assert subprocess.run(command, check=False, cwd=tmp_path).returncode == 1
    assert not marker.exists()
    joint.write_json(plan_path, {"host_commands_sha256": joint.digest(recipe_path)})
    assert subprocess.run(command, check=False, cwd=tmp_path).returncode == 1
    assert not marker.exists()


def test_memory_sample_is_optional_and_reads_only_memavailable(tmp_path):
    sample = tmp_path / "meminfo"
    assert joint.available_kib(sample) is None
    sample.write_text("MemFree: 90 kB\nMemAvailable:    120 kB\n")
    assert joint.available_kib(sample) == 120
    sample.write_text("MemAvailable: unknown")
    assert joint.available_kib(sample) is None
