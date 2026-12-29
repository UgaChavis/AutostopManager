"""Offline rehearsal only. All keys, dumps and snapshots are generated fixtures."""

import hashlib
import importlib.util
import io
from pathlib import Path
import sqlite3
import subprocess
import tarfile
from contextlib import closing

import pytest


spec = importlib.util.spec_from_file_location("recovery", Path(__file__).parents[1] / "scripts" / "prepare-recovery.py")
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)
joint = recovery.joint
store = recovery.store


@pytest.fixture
def daily(tmp_path):
    folder = tmp_path / "daily"
    folder.mkdir(mode=0o700)
    source = tmp_path / "synthetic.txt"
    source.write_text("synthetic-private-store-text")
    files, paths = store.inventory({"uploads": source})
    store.archive_files(folder / "files.tar", paths)
    (folder / "database.dump").write_bytes(b"PGDMP-synthetic")
    joint.write_json(
        folder / "manifest.json",
        {
            "schema": store.SCHEMA,
            "complete": True,
            "created_at": "2026-12-12T00:00:00Z",
            "source_files": files,
            "artifacts": {p.name: {"bytes": p.stat().st_size, "sha256": joint.digest(p)} for p in folder.iterdir()},
            "validation": dict.fromkeys(
                ("pg_archive_fully_streamed", "files_hashes_and_permissions", "source_stable_across_dump"), True
            ),
        },
    )
    for file in folder.iterdir():
        file.chmod(0o600)
    return folder


@pytest.fixture
def snapshots(tmp_path):
    directory = tmp_path / "snapshots"
    directory.mkdir(mode=0o700)
    for name, table in recovery.SQLITES.items():
        with closing(sqlite3.connect(directory / name)) as db:
            db.execute(f"CREATE TABLE {table}(payload TEXT)")
            db.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)")
        (directory / name).chmod(0o600)
    joint.write_json(directory / "idempotency.json", {})
    (directory / "not-exported.session").write_text("must-not-leave")
    return directory


def test_authenticated_envelope_excludes_sessions_and_never_overwrites(tmp_path, snapshots, daily):
    output = tmp_path / "out.cms"
    cert = tmp_path / "cert.pem"
    key = tmp_path / "test.pem"
    subprocess.run(
        [
            "/usr/bin/openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=synthetic",
        ],
        stderr=subprocess.DEVNULL,
        check=True,
    )

    fingerprint = joint.digest(cert)

    def seal(pin=fingerprint):
        return recovery.seal(snapshots, daily, cert, pin, output)

    with pytest.raises(joint.ReleaseError, match="recipient"):
        seal("0" * 64)
    assert not output.exists()
    result = seal()
    assert not result["restore_verified"] and not result["delivered"]
    assert result["files"] == 7 and result["cms_sha256"] == joint.digest(output)
    with pytest.raises(joint.ReleaseError, match="output_exists"):
        seal()
    encrypted = output.read_bytes()
    assert b"synthetic-private-store-text" not in encrypted

    def decrypt(payload):
        return subprocess.run(
            ["/usr/bin/openssl", "cms", "-decrypt", "-inform", "DER", "-recip", str(cert), "-inkey", str(key)],
            input=payload,
            capture_output=True,
        )

    assert decrypt(encrypted[: len(encrypted) // 2] + b"changed" + encrypted[len(encrypted) // 2 :]).returncode != 0
    decoded = decrypt(encrypted)
    assert decoded.returncode == 0
    with tarfile.open(fileobj=io.BytesIO(decoded.stdout)) as tar:
        assert set(tar.getnames()) == set(recovery.SQLITES) | {"idempotency.json", "SHA256SUMS"} | {
            "store/" + n for n in store.BACKUP_FILES
        }
        for line in tar.extractfile("SHA256SUMS").read().decode().splitlines():
            digest, name = line.split("  ")
            assert hashlib.sha256(tar.extractfile(name).read()).hexdigest() == digest


def test_database_and_receipt_marker_must_agree(snapshots):
    with closing(sqlite3.connect(snapshots / "inbound.sqlite3")) as db:
        db.execute(
            "CREATE TABLE transport_receipts(receipt_key TEXT PRIMARY KEY,entry TEXT,peer_id INTEGER,message_id INTEGER)"
        )
        db.execute("INSERT INTO metadata VALUES('transport_receipts_v1',?)", ("a" * 32,))
        db.commit()
    with pytest.raises(joint.ReleaseError, match="receipt_pair"):
        recovery.check_snapshots(snapshots)
    joint.write_json(snapshots / "idempotency.json", ["transport_receipts_v1", "a" * 32])
    recovery.check_snapshots(snapshots)
    (snapshots / "inbound.sqlite3-wal").touch()
    with pytest.raises(joint.ReleaseError, match="standalone"):
        recovery.check_snapshots(snapshots)


def test_daily_modified_or_unexpected_generation_fails_closed(daily):
    recovery.daily_generation(daily)
    (daily / "database.dump").write_bytes(b"PGDMP-different")
    with pytest.raises(joint.ReleaseError, match="artifact"):
        recovery.daily_generation(daily)


def test_catalog_requires_identical_hashes_and_restorable_archive(tmp_path):
    source = tmp_path / "catalog"
    vault = tmp_path / "vault"
    source.mkdir()
    vault.mkdir(mode=0o700)
    (source / "article").write_text("abcdef")
    first = recovery.catalog(source, vault)
    same = recovery.catalog(source, vault)
    assert same["reused"] and not first["reused"] and len(list(vault.iterdir())) == 1
    with tarfile.open(vault / (first["catalog_sha256"] + ".tar.gz")) as archive:
        assert archive.extractfile("article").read() == (source / "article").read_bytes()
    (source / "article").write_text("abcdeg")
    changed = recovery.catalog(source, vault)
    assert changed["catalog_sha256"] != same["catalog_sha256"] and not changed["reused"]
    output = vault / (changed["catalog_sha256"] + ".tar.gz")
    output.write_bytes(b"damaged")
    with pytest.raises(tarfile.TarError):
        recovery.catalog(source, vault)
    assert output.read_bytes() == b"damaged"


@pytest.mark.parametrize(
    ("state", "replace_crm", "restored_revision"),
    [
        ("opened", False, "d"),
        ("opened", True, "d"),
        ("restored", True, "d"),
        ("opened", True, "b"),
    ],
)
def test_inventory_distinguishes_versions_rehearsal_and_daily_copy(
    tmp_path, daily, monkeypatch, state, replace_crm, restored_revision
):
    release = tmp_path / "joint"
    destination = tmp_path / "store"
    release.mkdir(mode=0o700)
    manager = release / "backup"
    version = "a" * 40
    crm = recovery.sibling("verify-crm-backup-package")
    package = tmp_path / "package"
    package.mkdir()
    (package / "REVISION").write_text(version)
    checksums = {}
    for name in crm.PACKAGE_FILES:
        (package / name).write_bytes(b"trusted fixture")
        checksums[name] = joint.digest(package / name)
    joint.write_json(package / "source-manifest.json", checksums)
    helper = tmp_path / "store-helper"
    helper.write_bytes(b"older version")
    helper.chmod(0o700)
    monkeypatch.setitem(
        crm.verify.__globals__, "git_read", lambda root, kind, ref: b"commit\n" if kind == "-t" else b"trusted fixture"
    )
    crm.git_read = crm.verify.__globals__["git_read"]
    monkeypatch.setattr(recovery, "sibling", lambda _: crm)
    source = {"previous_crm_revision": "d" * 40, "previous_crm_image": "sha256:" + "1" * 64} if replace_crm else {}
    joint.write_json(
        release / "plan.json",
        {
            "format": "autostop.joint-release.v1",
            "joint_release_id": release.name,
            "manager_revision": "c" * 40,
            "store_revision": "e" * 40,
            "previous_manager_revision": "a" * 40,
            "previous_store_revision": "f" * 40,
            "crm_revision": ("b" if replace_crm else "d") * 40,
            "crm_image": "sha256:" + "2" * 64,
            **source,
        },
    )
    for path, files in [(manager, joint.MANAGER_ARTIFACTS), (destination, joint.STORE_ARTIFACTS)]:
        path.mkdir(mode=0o700)
        for name in files:
            joint.write_json(
                path / name,
                {
                    "crm_revision": restored_revision * 40,
                    **dict.fromkeys(
                        (
                            "manager_restore_verified",
                            "crm_restore_verified",
                            "scheduler_sqlite_verified",
                            "work_sqlite_verified",
                            "m2_current_state_verified",
                        ),
                        True,
                    ),
                },
            )
        (path / "SHA256SUMS").write_text("".join(f"{joint.digest(path / n)}  {n}\n" for n in files))
    joint.write_json(
        release / "receipt.json",
        {
            "format": "autostop.joint-release.receipt.v1",
            "state": state,
            "plan_sha256": joint.digest(release / "plan.json"),
            "store_backup": str(destination),
            "manager_manifest_sha256": joint.digest(manager / "SHA256SUMS"),
            "store_manifest_sha256": joint.digest(destination / "SHA256SUMS"),
        },
    )
    result = recovery.inventory(release, destination, daily, package, helper)
    assert result["joint_restore_recorded"] is (restored_revision == "d")
    assert result["store_daily_restored"] is None
    assert result["release_revisions"]["crm"] == ("b" if replace_crm and state == "opened" else "d") * 40
    assert result["expected_backup_crm_revision"] == "d" * 40
    assert result["crm_package_matches_release"] and not result["store_helper_matches_release"]
    assert result["store_daily_helper_sha256"] is None and result["store_helper_sha256"] == joint.digest(helper)
    (destination / "database.dump").write_bytes(b"modified")
    with pytest.raises(joint.ReleaseError, match="digest_mismatch"):
        recovery.inventory(release, destination, daily, package, helper)


@pytest.mark.parametrize("malformed", ['{"k":{},"k":{}}', '{"k":{"peer_id":1,"peer_id":1}}', '{"k":"invalid"}'])
def test_backup_rejects_ledger_that_bridge_cannot_load(snapshots, malformed):
    (snapshots / "idempotency.json").write_text(malformed)
    with pytest.raises(ValueError, match="idempotency_state_invalid"):
        recovery.check_snapshots(snapshots)


@pytest.mark.parametrize(
    "raw",
    [
        '{"peer_id":1,"message_id":3}',
        '{"peer_id":2,"message_id":4}',
        '{"peer_id":2,"peer_id":2,"message_id":3}',
        '"invalid"',
    ],
)
def test_sqlite_receipt_must_match_both_indexes(snapshots, raw):
    joint.write_json(snapshots / "idempotency.json", ["transport_receipts_v1", "a" * 32])
    with closing(sqlite3.connect(snapshots / "inbound.sqlite3")) as db:
        db.execute(
            "CREATE TABLE transport_receipts(receipt_key TEXT PRIMARY KEY,entry TEXT,peer_id INTEGER,message_id INTEGER)"
        )
        db.execute("INSERT INTO metadata VALUES('transport_receipts_v1',?)", ("a" * 32,))
        db.execute("INSERT INTO transport_receipts VALUES('x',?,2,3)", (raw,))
        db.commit()
    with pytest.raises(ValueError, match="inbox_receipt_store_invalid"):
        recovery.check_snapshots(snapshots)


def test_catalog_rejects_changed_source_before_publication(tmp_path, monkeypatch):
    source = tmp_path / "catalog"
    vault = tmp_path / "vault"
    source.mkdir()
    vault.mkdir(mode=0o700)
    article = source / "article"
    article.write_bytes(b"original")
    archive = recovery.backup.archive

    def change_then_archive(*args, **kwargs):
        article.write_bytes(b"modified")
        return archive(*args, **kwargs)

    monkeypatch.setattr(recovery.backup, "archive", change_then_archive)
    with pytest.raises(recovery.backup.BackupError, match="backup_source_changed"):
        recovery.catalog(source, vault)
    assert not list(vault.iterdir())
