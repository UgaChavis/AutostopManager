#!/usr/bin/env python3
"""Coordinate a Store deployment with Manager and CRM under a single release ID."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path("/var/lib/autostop-joint-release")
STORE_BACKUPS = Path("/opt/autostop-app-backups")
STORE_GATES = Path("/opt/autostop-app-deploys/release-gates")
MANAGER_CURRENT = Path("/opt/autostop-manager-releases/current")
WORK_CURRENT = Path("/opt/autostop-work-telegram-releases/current")
REVISION = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"
RELEASE_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
STAMP = r"[0-9]{8}-[0-9]{6}"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
PHASES = {
    "begin": False,
    "checkpoint": True,
    "activate": False,
    "accept": True,
    "opened": True,
    "rollback": False,
    "rollback-open": True,
    "unresolved": False,
}
MANAGER_ARTIFACTS = {
    "crm-data.tar.gz",
    "manager-runtime.tar.gz",
    "scheduler-registry.sqlite3",
    "isolated-restore.json",
}
STORE_ARTIFACTS = {"source.tar.gz", "database.dump", "uploads.tar.gz", "metadata.env"}


class ReleaseError(Exception):
    """A bounded error whose text never includes request or configuration details."""


def require(condition, code):
    if not condition:
        raise ReleaseError(code)


def secure(path, *, directory=False, private=True):
    require(path.resolve(strict=True) == path, "path_not_physical")
    info = path.stat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    allowed = 0o077 if private else 0o022
    require(info.st_uid == os.geteuid() and not info.st_mode & allowed, "path_permissions_invalid")
    require(expected_type(info.st_mode), "path_type_invalid")
    return path


def read_json(path):
    with secure(path).open(encoding="utf-8") as handle:
        return json.load(handle)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, contents):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(contents, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def verify_backup(root, required):
    secure(root, directory=True)
    checksums = secure(root / "SHA256SUMS", private=False)
    names = set()
    for line in checksums.read_text(encoding="ascii").splitlines():
        match = re.fullmatch(rf"({DIGEST}) [ *]([a-zA-Z0-9_./-]+)", line)
        require(match is not None, "backup_manifest_invalid")
        expected, name = match.groups()
        relative = Path(name)
        require(not relative.is_absolute() and ".." not in relative.parts, "backup_member_invalid")
        relative_name = relative.as_posix()
        require(relative_name not in names, "backup_member_duplicate")
        names.add(relative_name)
        require(digest(secure(root / relative, private=False)) == expected, "backup_digest_mismatch")
    require(required <= names, "backup_incomplete")
    return digest(checksums)


def available_kib(path=Path("/proc/meminfo")):
    """A host-wide boundary sample, never an estimate of a process peak."""
    try:
        match = re.search(r"^MemAvailable:\s+([0-9]+) kB$", path.read_text(), re.MULTILINE)
        return int(match[1]) if match else None
    except (OSError, ValueError):
        return None


def previous_crm(plan):
    """The backup and rollback belong to the CRM running before the window."""
    supplied = "previous_crm_revision" in plan
    require(supplied == ("previous_crm_image" in plan), "previous_crm_pair_incomplete")
    prefix = "previous_" if supplied else ""
    revision = plan.get(prefix + "crm_revision")
    image = plan.get(prefix + "crm_image")
    require(isinstance(revision, str) and re.fullmatch(REVISION, revision), "previous_crm_revision_invalid")
    require(isinstance(image, str) and re.fullmatch(rf"sha256:{DIGEST}", image), "previous_crm_image_invalid")
    return revision, image


def docker_identity(container):
    output = subprocess.check_output(
        [
            "/usr/bin/docker",
            "inspect",
            "--format",
            '{{.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}} {{.State.Status}}',
            container,
        ],
        env=ENV,
        timeout=8,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return output.strip().split()


class JointRelease:
    def __init__(self, directory, release_id, store_revision, lock_fd):
        self.directory = directory
        self.plan_path = directory / "plan.json"
        self.plan = read_json(self.plan_path)
        self.plan_hash = digest(self.plan_path)
        self.receipt_path = directory / "receipt.json"
        self.active_path = directory.parent / "active.json"
        self.release_id = release_id
        self.lock_fd = lock_fd
        require(self.plan.get("format") == "autostop.joint-release.v1", "plan_format_invalid")
        require(self.plan.get("joint_release_id") == release_id, "release_id_mismatch")
        require(self.plan.get("store_revision") == store_revision, "store_revision_mismatch")
        for name in ("manager_revision", "previous_manager_revision", "previous_store_revision", "crm_revision"):
            require(re.fullmatch(REVISION, self.plan[name]), "plan_revision_invalid")
        for name in ("store_image", "previous_store_image", "crm_image"):
            require(re.fullmatch(rf"sha256:{DIGEST}", self.plan[name]), "plan_image_invalid")
        self.previous_crm_revision, self.previous_crm_image = previous_crm(self.plan)
        require(type(self.plan["expires_at"]) is int and self.plan["expires_at"] > 0, "plan_deadline_invalid")
        self.host = secure(directory / "host", private=False)
        require(digest(self.host) == self.plan["host_sha256"], "host_driver_changed")
        self.receipt = (
            read_json(self.receipt_path)
            if self.receipt_path.exists()
            else {"format": "autostop.joint-release.receipt.v1", "plan_sha256": self.plan_hash, "state": "prepared"}
        )
        require(self.receipt.get("plan_sha256") == self.plan_hash, "plan_changed")

    def record(self, state, **fields):
        self.receipt.update(state=state, **fields)
        write_json(self.receipt_path, self.receipt)

    def expect(self, *states):
        require(self.receipt["state"] in states, "phase_out_of_order")

    def expect_owner(self):
        require(
            read_json(self.active_path) == {"joint_release_id": self.release_id, "plan_sha256": self.plan_hash},
            "active_release_mismatch",
        )

    def finish(self, state):
        self.expect_owner()
        self.record(state)
        self.active_path.unlink()
        sync_directory(self.active_path.parent)

    def host_action(self, action):
        # A root-authorized, checksummed host adapter owns the M2 operations.
        # Workflow inputs never select executable paths, arguments or environment.
        require(digest(self.host) == self.plan["host_sha256"], "host_driver_changed")
        start = time.monotonic()
        observation = {"action": action, "unix_start": time.time(), "available_kib_before": available_kib()}
        subprocess.run(
            ["/usr/bin/timeout", "--kill-after=5s", "580s", str(self.host), action, str(self.plan_path)],
            cwd=self.directory,
            env=ENV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(self.lock_fd,),
            check=True,
        )

        # Persist on the existing state transition, without an extra write under hold.
        observation.update(elapsed_ms=round(1000 * (time.monotonic() - start)), available_kib_after=available_kib())
        self.receipt.setdefault("host_actions", []).append(observation)

    def identity(self, *, previous=False):
        prefix = "previous_" if previous else ""
        expected = self.plan[prefix + "manager_revision"]
        for key, current in (("manager_snapshot", MANAGER_CURRENT), ("work_snapshot", WORK_CURRENT)):
            snapshot = Path(self.plan[prefix + key])
            require(snapshot.is_absolute() and snapshot.parent == current.parent, "snapshot_path_invalid")
            require(snapshot != current and current.resolve(strict=True) == snapshot, "snapshot_binding_mismatch")
            secure(snapshot, directory=True, private=False)
            revision_file = secure(snapshot / "REVISION", private=False)
            require(revision_file.read_text(encoding="ascii").strip() == expected, "snapshot_revision_mismatch")
        require(
            docker_identity("autostopcrm")
            == [
                self.previous_crm_image if previous else self.plan["crm_image"],
                self.previous_crm_revision if previous else self.plan["crm_revision"],
                "running",
            ],
            "crm_identity_mismatch",
        )
        require(
            docker_identity("autostop-app")
            == [self.plan[prefix + "store_image"], self.plan[prefix + "store_revision"], "running"],
            "store_identity_mismatch",
        )

    def store_path(self, argument, *, gate=False, rollback=False):
        parent = STORE_GATES if gate else STORE_BACKUPS
        suffix = "-rollback" if rollback else ""
        path = Path(argument)
        require(path.parent == parent, "store_path_invalid")
        require(
            re.fullmatch(rf"{STAMP}-{self.plan['store_revision']}{suffix}", path.name),
            "store_generation_invalid",
        )
        secure(parent, directory=True, private=False)
        return path

    def begin(self):
        self.expect("prepared")
        require(not os.path.lexists(self.active_path), "active_release_exists")
        self.identity(previous=True)
        require(not (self.directory / "backup").exists(), "manager_backup_already_exists")
        write_json(self.active_path, {"joint_release_id": self.release_id, "plan_sha256": self.plan_hash})
        self.record("holding")
        self.host_action("hold")
        self.record("held")

    def checkpoint(self, argument):
        self.expect("held")
        store = self.store_path(argument)
        require(
            secure(store / ".joint-release-pin").read_text(encoding="ascii").strip() == self.release_id,
            "store_checkpoint_unpinned",
        )
        self.verify_stopped_writers()
        self.record("capturing", store_backup=str(store), candidate_gate=str(STORE_GATES / store.name))
        self.host_action("snapshot")
        manager = self.directory / "backup"
        restore = read_json(manager / "isolated-restore.json")
        required_checks = (
            "crm_restore_verified",
            "manager_restore_verified",
            "scheduler_sqlite_verified",
            "work_sqlite_verified",
            "m2_current_state_verified",
        )
        require(
            restore.get("crm_revision") == self.previous_crm_revision
            and all(restore.get(key) is True for key in required_checks),
            "manager_restore_unverified",
        )
        manager_checksum = verify_backup(manager, MANAGER_ARTIFACTS)
        store_checksum = verify_backup(store, STORE_ARTIFACTS)
        metadata = secure(store / "metadata.env").read_text(encoding="ascii").splitlines()
        require(
            f"incoming_git_sha={self.plan['store_revision']}" in metadata
            and f"previous_image_id={self.plan['previous_store_image']}" in metadata,
            "store_backup_identity_mismatch",
        )
        self.verify_stopped_writers()
        self.record(
            "checkpointed",
            manager_manifest_sha256=manager_checksum,
            store_manifest_sha256=store_checksum,
        )

    def verify_stopped_writers(self):
        require(
            docker_identity("autostopcrm") == [self.previous_crm_image, self.previous_crm_revision, "exited"],
            "crm_writer_not_stopped",
        )
        require(
            docker_identity("autostop-app")
            == [self.plan["previous_store_image"], self.plan["previous_store_revision"], "exited"],
            "store_writer_not_stopped",
        )

    def activate(self):
        self.expect("checkpointed")
        self.record("activating")
        self.host_action("activate")
        self.record("activated")

    def candidate_gate(self, argument):
        gate = self.store_path(argument, gate=True)
        require(str(gate) == self.receipt.get("candidate_gate"), "candidate_gate_mismatch")
        return gate

    def accept(self, argument):
        self.expect("activated")
        gate = self.candidate_gate(argument)
        require(not os.path.lexists(gate), "candidate_gate_already_open")
        self.identity()
        self.host_action("accept")
        self.identity()
        require(not os.path.lexists(gate), "candidate_gate_opened_during_check")
        self.record("accepted")

    def opened(self, argument):
        self.expect("accepted")
        secure(self.candidate_gate(argument), directory=True, private=False)
        self.identity()
        self.record("opening")
        self.host_action("open")
        self.finish("opened")

    def rollback(self):
        self.expect("held", "capturing", "checkpointed", "activating", "activated", "accepted")
        gate = self.receipt.get("candidate_gate")
        require(not gate or not os.path.lexists(gate), "rollback_after_open")
        self.record("rolling_back", rollback_from=self.receipt["state"])
        self.host_action("rollback")
        self.record("rolled_back")

    def rollback_open(self, argument):
        self.expect("rolled_back")
        gate = self.store_path(argument, gate=True, rollback=True)
        candidate = self.receipt.get("candidate_gate")
        require(not candidate or str(gate) == candidate + "-rollback", "rollback_gate_mismatch")
        require(not os.path.lexists(gate), "rollback_gate_already_open")
        self.identity(previous=True)
        self.host_action("check-rollback")
        self.identity(previous=True)
        self.record("rollback_opening", rollback_gate=str(gate))
        gate.mkdir(mode=0o755)
        sync_directory(gate.parent)
        self.host_action("open")
        self.finish("restored")

    def unresolved(self):
        if self.receipt["state"] not in {"opened", "restored", "unresolved"}:
            self.record("unresolved", unresolved_from=self.receipt["state"])


def execute(root, phase, release_id, store_revision, argument=None):
    require(re.fullmatch(RELEASE_ID, release_id), "release_id_invalid")
    require(re.fullmatch(REVISION, store_revision), "store_revision_invalid")
    require((argument is not None) == PHASES[phase], "phase_argument_invalid")
    secure(root, directory=True)
    directory = secure(root / release_id, directory=True)
    fd = os.open(root / "coordinator.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd) as lock:
        secure(root / "coordinator.lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release = JointRelease(directory, release_id, store_revision, lock.fileno())
        if phase in {"begin", "checkpoint", "activate", "accept"}:
            require(time.time() < release.plan["expires_at"], "release_window_expired")
        if phase != "begin" and release.receipt["state"] not in {"opened", "restored"}:
            release.expect_owner()
        operation = getattr(release, phase.replace("-", "_"))
        operation(argument) if argument is not None else operation()
        return release.receipt["state"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("joint_release_id")
    parser.add_argument("store_revision")
    parser.add_argument("argument", nargs="?")
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0, "root_required")
        state = execute(ROOT, args.phase, args.joint_release_id, args.store_revision, args.argument)
    except ReleaseError as exc:
        print(f"joint_release_error={exc}", flush=True)
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("joint_release_error=phase_failed", flush=True)
        return 1
    print(f"joint_release_state={state}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
