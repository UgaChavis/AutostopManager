#!/usr/bin/env python3
"""Check or seal already staged component backups offline. No delivery or rotation."""

import argparse
import hashlib
import json
import os
import re
import runpy
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from autostop_manager.telegram_inbox import checked_receipts, checked_transport_rows, receipt_fields


def sibling(name):
    return SimpleNamespace(**runpy.run_path(str(Path(__file__).resolve().with_name(name + ".py"))))


backup = sibling("autostop-complete-backup")
store = sibling("store-backup")
joint = sibling("autostop-joint-release")
require = joint.require
SQLITES = {"manager.sqlite3": "manager_runs", "scheduler.sqlite3": "manager_automations", "inbound.sqlite3": "jobs"}


def catalog(source, destination):
    """Publish a self-contained, content-addressed catalog in a private vault."""
    joint.secure(destination, directory=True)
    require(not destination.is_relative_to(source.resolve()), "vault_inside_source")
    hashes = {name: joint.digest(path) for name, path in backup.entries(source).items()}
    require(bool(hashes), "catalog_empty")
    identity = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    output = destination / (identity + ".tar.gz")
    reused = output.exists()
    if not reused:
        with tempfile.TemporaryDirectory(dir=destination) as stage:
            path = Path(stage) / "catalog.tar.gz"
            backup.archive(source, path, expected_hashes=hashes)
            backup.sync(path)
            os.link(path, output)
            backup.sync(destination)
    require(backup.archive_hashes(joint.secure(output)) == hashes, "catalog_restore_mismatch")
    require(hashes == {n: joint.digest(p) for n, p in backup.entries(source).items()}, "catalog_changed")
    return {
        "catalog_sha256": identity,
        "archive_sha256": joint.digest(output),
        "files": len(hashes),
        "archive_bytes": output.stat().st_size,
        "reused": reused,
    }


def daily_generation(directory):
    """Recheck the exact Store generation, including archive contents and modes."""
    joint.secure(directory, directory=True)
    require(store.previous_backup_problem(directory) is None, "store_generation_invalid")
    with joint.secure(directory / "database.dump").open("rb") as handle:
        require(handle.read(5) == b"PGDMP", "store_artifact_invalid")
    manifest = joint.read_json(directory / "manifest.json")
    for name in ("database.dump", "files.tar"):
        path = joint.secure(directory / name)
        require(
            manifest["artifacts"][name] == {"bytes": path.stat().st_size, "sha256": joint.digest(path)},
            "store_artifact_invalid",
        )
    require(
        all(
            manifest["validation"][k] is True
            for k in ("pg_archive_fully_streamed", "files_hashes_and_permissions", "source_stable_across_dump")
        ),
        "store_validation_incomplete",
    )
    store.verify_archive(directory / "files.tar", manifest["source_files"])
    return manifest


def inventory(release, store_backup, generation, crm_package, store_helper):
    """Local review of application, backup and helper versions without contacting runtimes."""
    joint.secure(release, directory=True)
    plan = joint.read_json(release / "plan.json")
    receipt = joint.read_json(release / "receipt.json")
    require(
        plan["format"] == "autostop.joint-release.v1"
        and receipt["format"] == "autostop.joint-release.receipt.v1"
        and receipt["store_backup"] == str(store_backup)
        and receipt["plan_sha256"] == joint.digest(release / "plan.json")
        and plan["joint_release_id"] == release.name
        and receipt["state"] in {"opened", "restored"},
        "release_not_final",
    )
    for kind, directory, files in (
        ("manager", release / "backup", joint.MANAGER_ARTIFACTS),
        ("store", store_backup, joint.STORE_ARTIFACTS),
    ):
        require(joint.verify_backup(directory, files) == receipt[kind + "_manifest_sha256"], "backup_pair_mismatch")
    restore = joint.read_json(release / "backup/isolated-restore.json")
    prefix = "previous_" if receipt["state"] == "restored" else ""
    source_crm, _ = joint.previous_crm(plan)
    revisions = {
        "manager": plan[prefix + "manager_revision"],
        "crm": source_crm if prefix else plan["crm_revision"],
        "store": plan[prefix + "store_revision"],
    }
    require(all(re.fullmatch(joint.REVISION, value) for value in revisions.values()), "revision_invalid")
    crm = sibling("verify-crm-backup-package")
    version = crm.package_bytes(crm_package, "REVISION").decode().strip()
    root = Path(__file__).resolve().parents[1]
    crm.verify(root, version, crm_package)
    helper = joint.digest(joint.secure(store_helper, private=False))
    daily = daily_generation(generation)
    producer = daily.get("helper_sha256")
    require(producer is None or re.fullmatch(joint.DIGEST, producer), "helper_invalid")
    created = datetime.fromisoformat(daily["created_at"])
    require(created.tzinfo is not None, "timestamp_invalid")
    return {
        "release_revisions": revisions,
        "release_state": receipt["state"],
        "expected_backup_crm_revision": source_crm,
        "joint_restore_recorded": restore.get("crm_revision") == source_crm
        and all(
            restore.get(k) is True
            for k in (
                "manager_restore_verified",
                "crm_restore_verified",
                "scheduler_sqlite_verified",
                "work_sqlite_verified",
                "m2_current_state_verified",
            )
        ),
        "crm_package_revision": version,
        "crm_package_matches_release": all(
            crm.package_bytes(crm_package, n) == crm.git_read(root, "blob", f"{revisions['manager']}:scripts/{n}")
            for n in crm.PACKAGE_FILES
        ),
        "store_helper_sha256": helper,
        "store_helper_matches_release": helper
        == hashlib.sha256(crm.git_read(root, "blob", f"{revisions['manager']}:scripts/store-backup.py")).hexdigest(),
        "store_daily_created_at": created.isoformat(),
        "store_daily_helper_sha256": producer,
        "store_daily_restored": None,
        "checked_at": backup.stamp(),
    }


def check_snapshots(directory):
    joint.secure(directory, directory=True)
    for name, table in SQLITES.items():
        path = joint.secure(directory / name)
        require(
            not any(os.path.lexists(str(path) + suffix) for suffix in ("-shm", "-wal", "-journal")),
            "snapshot_not_standalone",
        )
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "snapshot_invalid")
            require(
                db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone(),
                "snapshot_wrong_component",
            )
    receipts = json.loads(joint.secure(directory / "idempotency.json").read_bytes(), object_pairs_hook=receipt_fields)
    with closing(
        sqlite3.connect((directory / "inbound.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as connection:
        marker = connection.execute("SELECT value FROM metadata WHERE key='transport_receipts_v1'").fetchone()
        if marker:
            require(re.fullmatch(r"[0-9a-f]{32}", marker[0]), "receipt_id_invalid")
            require(receipts == ["transport_receipts_v1", marker[0]], "receipt_pair_invalid")
            checked_transport_rows(
                connection.execute("SELECT receipt_key,entry,peer_id,message_id FROM transport_receipts")
            )
        else:
            checked_receipts(receipts)
            require(
                not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='transport_receipts'").fetchone(),
                "receipt_pair_invalid",
            )


def seal(snapshots, generation, certificate, pin, output):
    """Only the named component files go into a CMS authenticated envelope."""
    joint.secure(output.parent, directory=True)
    require(not output.is_relative_to(snapshots) and not output.is_relative_to(generation), "destination_inside_source")
    require(not os.path.lexists(output), "output_exists")
    cert = certificate.read_bytes()
    require(hashlib.sha256(cert).hexdigest() == pin, "recipient_mismatch")
    files = {
        **{name: snapshots / name for name in (*SQLITES, "idempotency.json")},
        **{"store/" + name: generation / name for name in store.BACKUP_FILES},
    }
    before = {n: joint.digest(joint.secure(p)) for n, p in files.items()}
    check_snapshots(snapshots)
    daily_generation(generation)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        recipient = Path(temp) / "recipient.pem"
        recipient.write_bytes(cert)
        envelope = Path(temp) / "recovery.cms"
        command = [
            "/usr/bin/openssl",
            "cms",
            "-encrypt",
            "-binary",
            "-aes-256-gcm",
            "-stream",
            "-outform",
            "DER",
            str(recipient),
        ]
        with (
            envelope.open("xb") as handle,
            subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=handle, stderr=subprocess.DEVNULL, env=joint.ENV
            ) as process,
        ):
            with process.stdin, tarfile.open(mode="w|", fileobj=process.stdin, dereference=True) as target:
                for name, path in sorted(files.items()):
                    with path.open("rb") as source:
                        target.addfile(target.gettarinfo(fileobj=source, arcname=name), source)
                checksums = Path(temp) / "SHA256SUMS"
                checksums.write_text("".join(f"{sha}  {name}\n" for name, sha in sorted(before.items())))
                target.add(checksums, arcname=checksums.name)
            require(process.wait() == 0, "encryption_failed")
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        require(before == {n: joint.digest(joint.secure(p)) for n, p in files.items()}, "source_changed")
        os.link(envelope, output)
        backup.sync(output.parent)
    return {
        "cms_sha256": joint.digest(output),
        "recipient_sha256": pin,
        "files": len(files),
        "global_atomic_snapshot": False,
        "delivered": False,
        "restore_verified": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(required=True)
    for operation, arguments in (
        (catalog, "source destination"),
        (inventory, "release store_backup generation crm_package store_helper"),
        (seal, "snapshots generation certificate pin output"),
    ):
        mode = modes.add_parser(operation.__name__)
        mode.set_defaults(operation=operation)
        for name in arguments.split():
            mode.add_argument("--" + name.replace("_", "-"), required=True, type=str if name == "pin" else Path)
    args = vars(parser.parse_args())
    os.umask(0o077)
    try:
        result = args.pop("operation")(**args)
    except (
        RuntimeError,
        EOFError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        sqlite3.Error,
        subprocess.SubprocessError,
        tarfile.TarError,
        joint.ReleaseError,
    ):
        print(json.dumps({"ok": False, "error": "recovery_check_failed"}))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
