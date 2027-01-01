"""Storage security regressions using disposable tmpfs and synthetic VINs only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time
from typing import Any

import pytest

from autostop_manager import j1_research as general
from autostop_manager import j1_vin_research as api
from autostop_manager import j1_vin_store as store

VIN = "Z94K241BBKR000000"
OTHER = "1HGCM82673A000000"


@pytest.fixture
def private_stores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = Path(tempfile.mkdtemp(prefix="autostop-vin-store-test-", dir="/dev/shm"))
    disk = tmp_path / "isolated-general"
    monkeypatch.setenv("AUTOSTOP_J1_CACHE_DIR", str(disk))
    monkeypatch.setenv("AUTOSTOP_J1_VIN_CACHE_DIR", str(root))
    monkeypatch.setenv("AUTOSTOP_J1_VIN_RESEARCH_ENABLED", "1")
    assert store._is_tmpfs(root)
    assert root.stat().st_mode & 0o777 == 0o700
    try:
        yield root, disk
    finally:
        # Remove only this test's private tree, including its own tmpfs outputs.
        shutil.rmtree(root)
        assert not root.exists()


def start(key: str = "synthetic-start-key", vin: str = VIN) -> str:
    result = api.j1_research_vin(vin, key)
    assert result["ok"], result
    return result["job_id"]


def finish(job_id: str, status: str = "completed") -> None:
    with store.connect(job_id, transaction=True) as connection:
        current = store.metadata(connection)
        current.update(collection_status=status, stop_reason="synthetic_collection_complete")
        connection.execute("UPDATE queries SET status='done'")
        store.write_metadata(connection, current)
    store.set_stub(job_id, status)


def queue_rows() -> list[dict[str, Any]]:
    with general._db(readonly=True) as connection:
        return [dict(row) for row in connection.execute("SELECT * FROM jobs ORDER BY id")]


def assert_disk_deidentified(disk: Path, *, expected_queries: int = 0) -> None:
    needles = (VIN.encode(), OTHER.encode(), hashlib.sha256(VIN.encode()).hexdigest().encode())
    for path in disk.rglob("*"):
        if path.is_file():
            body = path.read_bytes()
            assert all(needle not in body for needle in needles), path.name
    with general._db(readonly=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM queries").fetchone()[0] == expected_queries
        assert connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM documents_fts").fetchone()[0] == 0


def test_runtime_status_survives_sqlite_journal_disappearing_during_scan(private_stores, monkeypatch) -> None:
    root, _disk = private_stores
    database = root / "synthetic.sqlite3"
    journal = root / "synthetic.sqlite3-journal"
    original_lstat = Path.lstat
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        connection.execute("CREATE TABLE fixture (value INTEGER)")
        connection.execute("INSERT INTO fixture VALUES (1)")
        assert journal.is_file()

        def commit_during_scan(path: Path):
            if path == journal:
                connection.commit()
            return original_lstat(path)

        monkeypatch.setattr(Path, "lstat", commit_during_scan)
        assert store.runtime_status()["ready"] is True
        assert not journal.exists()
        assert store.used_bytes(root) == database.stat().st_size
        monkeypatch.setattr(store, "MAX_STORE_BYTES", database.stat().st_size - 1)
        assert store.runtime_status()["error"] == "vin_storage_limit_reached"


def test_runtime_status_does_not_ignore_unreadable_storage_entry(private_stores, monkeypatch) -> None:
    root, _disk = private_stores
    inaccessible = root / "synthetic.sqlite3"
    inaccessible.touch()
    original_lstat = Path.lstat

    def deny_during_scan(path: Path):
        if path == inaccessible:
            raise PermissionError("synthetic stat denied")
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", deny_during_scan)

    assert store.runtime_status() == {"enabled": True, "ready": False, "error": "vin_store_unavailable"}


def test_private_tmpfs_state_and_persistent_queue_stub_are_separate(private_stores) -> None:
    root, disk = private_stores
    job_id = start()
    database = root / job_id / "research.sqlite3"
    assert database.stat().st_mode & 0o777 == 0o600
    with store.connect(job_id) as connection:
        current = store.metadata(connection)
        assert current["vin"] == VIN
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert connection.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert connection.execute("PRAGMA secure_delete").fetchone()[0] == 1
    rows = queue_rows()
    assert len(rows) == 1 and rows[0]["profile"] == "vin"
    assert rows[0]["objective"] == "Independent VIN public research"
    assert rows[0]["automotive_context"] == ""
    assert_disk_deidentified(disk)


def test_same_key_reuses_one_job_even_when_concurrent(private_stores) -> None:
    _root, disk = private_stores
    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(executor.map(lambda _number: start(), range(2)))
    assert ids[0] == ids[1]
    assert len(queue_rows()) == 1
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("status", ["completed", "cancelled", "failed"])
def test_general_capacity_prune_preserves_live_vin_routing_and_receipt(private_stores, monkeypatch, status) -> None:
    root, disk = private_stores
    job_id = start()
    finish(job_id, status)
    before = general.research_status(job_id)
    assert before["ok"] and before["expires_at"] > time.time() + 23 * 3600
    monkeypatch.setattr(general, "MAX_CORPUS_BYTES", 1)

    with general._db() as connection:
        general._prune(connection)

    routed = general.research_status(job_id)
    replay = api.j1_research_vin(VIN, "synthetic-start-key")
    assert routed["ok"] and routed["collection_status"] == status
    assert replay["ok"] and replay["job_id"] == job_id
    assert replay["expires_at"] == before["expires_at"]
    assert (root / job_id / "research.sqlite3").is_file()
    assert len(queue_rows()) == 1
    assert_disk_deidentified(disk)


def test_capacity_prune_keeps_active_general_job_and_removes_completed_corpus(private_stores, monkeypatch) -> None:
    _root, disk = private_stores
    job_id = start()
    finish(job_id)
    completed = general.start_research("Synthetic public corpus", ["synthetic public query"])["job_id"]
    document_id = "d" * 32
    with general._db() as connection:
        connection.execute("UPDATE jobs SET status='completed' WHERE id=?", (completed,))
        connection.execute(
            """INSERT INTO documents(id,job_id,url,canonical_url,status,body,created_at) VALUES(?,?,?,?,?,?,?)""",
            (
                document_id,
                completed,
                "https://example.org/synthetic",
                "https://example.org/synthetic",
                "fetched",
                "public text",
                general._utcnow(),
            ),
        )
        connection.execute(
            "INSERT INTO documents_fts(job_id,document_id,title,body) VALUES(?,?,?,?)",
            (completed, document_id, "Synthetic source", "public text"),
        )
        connection.commit()
    active = general.start_research("Another public question", ["another public query"])["job_id"]
    monkeypatch.setattr(general, "MAX_CORPUS_BYTES", 1)

    with general._db() as connection:
        general._prune(connection)
        assert {row[0] for row in connection.execute("SELECT id FROM jobs")} == {job_id, active}
        assert connection.execute("SELECT COUNT(*) FROM queries WHERE job_id=?", (completed,)).fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM documents WHERE job_id=?", (completed,)).fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM documents_fts WHERE job_id=?", (completed,)).fetchone()[0] == 0
    assert general.research_status(job_id)["ok"]
    assert general.research_status(active)["status"] == "queued"
    assert_disk_deidentified(disk, expected_queries=1)


@pytest.mark.parametrize("loss", ["job", "database", "root"])
def test_capacity_prune_preserves_lost_vin_diagnostic_with_feature_disabled(private_stores, monkeypatch, loss) -> None:
    root, disk = private_stores
    job_id = start()
    finish(job_id)
    if loss == "database":
        (root / job_id / "research.sqlite3").unlink()
    else:
        shutil.rmtree(root / job_id if loss == "job" else root)
    monkeypatch.setenv("AUTOSTOP_J1_VIN_RESEARCH_ENABLED", "0")
    monkeypatch.setattr(general, "MAX_CORPUS_BYTES", 1)
    try:
        with general._db() as connection:
            general._prune(connection)
        for read in (general.research_status, general.research_results, general.research_report):
            result = read(job_id)
            assert result == store.error("vin_ephemeral_state_lost", job_id)
        if loss == "root":
            assert not root.exists()
        assert api.j1_research_vin(VIN, "synthetic-start-key") == store.error("vin_research_disabled")
        assert not (root / job_id / "research.sqlite3").exists()
        assert [(row["id"], row["status"], row["error"]) for row in queue_rows()] == [
            (job_id, "failed", "vin_ephemeral_state_lost")
        ]
        assert_disk_deidentified(disk)
    finally:
        # Restore only this fixture's owned root so its normal cleanup can run.
        if not root.exists():
            root.mkdir(mode=0o700)


def test_capacity_routing_grace_covers_creation_timestamp_roundoff_without_extending_private_ttl(
    private_stores, monkeypatch
) -> None:
    root, disk = private_stores
    job_id = start()
    finish(job_id)
    created = float(int(time.time())) + 0.75
    expiry = created + store.RETENTION_SECONDS
    with store.connect(job_id, transaction=True) as connection:
        current = store.metadata(connection)
        current.update(created_at=created, expires_at=expiry)
        store.write_metadata(connection, current)
    with general._db() as connection:
        connection.execute(
            "UPDATE jobs SET created_at=? WHERE id=?",
            (datetime.fromtimestamp(created, UTC).isoformat(timespec="seconds"), job_id),
        )
        connection.commit()
    clock = [expiry - 0.000001]

    class ClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock[0], tz)

    monkeypatch.setattr(general, "datetime", ClockDatetime)
    monkeypatch.setattr(store.time, "time", lambda: clock[0])
    monkeypatch.setattr(general, "MAX_CORPUS_BYTES", 1)
    with general._db() as connection:
        general._prune(connection)
    assert general.research_status(job_id)["expires_at"] == expiry
    assert api.j1_research_vin(VIN, "synthetic-start-key")["job_id"] == job_id

    # Routing grace is only for the de-identified pointer: the private corpus
    # disappears at its original floating-point expiry, even during that grace.
    clock[0] = expiry
    store.prune()
    assert not (root / job_id).exists()
    assert queue_rows()[0]["error"] == "vin_job_expired"
    marker = queue_rows()[0]
    for read in (general.research_status, general.research_results, general.research_report):
        assert read(job_id) == store.error("vin_job_expired", job_id)
    assert queue_rows()[0] == marker
    with general._db() as connection:
        general._prune(connection)
    assert len(queue_rows()) == 1
    clock[0] = expiry + 1.1
    with general._db() as connection:
        general._prune(connection)
    assert queue_rows() == []
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("damage", ["malformed", "nonfinite", "oversized", "extended"])
def test_queue_fallback_bounds_damaged_metadata_cleanup_with_timestamp_roundoff(
    private_stores, monkeypatch, damage
) -> None:
    root, disk = private_stores
    job_id = start()
    finish(job_id)
    created_at = datetime.fromisoformat(queue_rows()[0]["created_at"]).timestamp()
    boundary = created_at + store.RETENTION_SECONDS + 1
    with store.connect(job_id, transaction=True) as connection:
        current = store.metadata(connection)
        current["expires_at"] = {"nonfinite": float("inf"), "oversized": 10**400}.get(damage, boundary + 3600)
        connection.execute(
            "UPDATE metadata SET payload=? WHERE id=1", ("{" if damage == "malformed" else json.dumps(current),)
        )
    clock = [boundary - 0.000001]
    monkeypatch.setattr(store.time, "time", lambda: clock[0])
    store.prune()
    assert (root / job_id / "research.sqlite3").exists()
    clock[0] = boundary
    store.prune()
    assert not (root / job_id).exists()
    assert queue_rows()[0]["error"] == ("vin_job_expired" if damage == "extended" else "vin_ephemeral_state_lost")
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("problem", ["unavailable", "invalid", "binary", "future"])
def test_damaged_job_without_a_usable_queue_date_expires_from_last_directory_change(
    private_stores, monkeypatch, problem
) -> None:
    root, disk = private_stores
    job = start()
    finish(job)
    fresh = start("another-synthetic-key", OTHER)
    path = root / job
    (path / "research.sqlite3").unlink()
    (path / "remaining.pdf").write_bytes(VIN.encode())
    boundary = path.stat().st_mtime + store.RETENTION_SECONDS
    # The neighbouring directory timestamp may predate its precise private start.
    with store.connect(fresh, transaction=True) as db:
        current = store.metadata(db)
        current.update(created_at=boundary - 60, expires_at=boundary - 60 + store.RETENTION_SECONDS)
        store.write_metadata(db, current)
    os.utime(root / fresh, (0, 0))
    with general._db() as db:
        db.execute(
            "UPDATE jobs SET created_at=? WHERE id=?",
            (datetime.fromtimestamp(boundary - 60, UTC).isoformat(timespec="seconds"), fresh),
        )
        if problem != "unavailable":
            wrong = {"invalid": "bad date", "binary": b"broken", "future": "9999-01-01T00:00:00+00:00"}
            db.execute("UPDATE jobs SET created_at=? WHERE id=?", (wrong[problem], job))
        db.commit()

    def locked(*_args, **_kwargs) -> None:
        raise sqlite3.OperationalError("temporary lock")

    with monkeypatch.context() as clock:
        if problem == "unavailable":
            clock.setattr(general, "_db", locked)
        clock.setattr(store.time, "time", lambda: boundary - 0.000001)
        store.prune()
        assert (path / "remaining.pdf").exists()
        clock.setattr(store.time, "time", lambda: boundary)
        store.prune()
        assert not path.exists()
        assert (root / fresh / "research.sqlite3").is_file()
    if problem != "unavailable":
        assert next(row for row in queue_rows() if row["id"] == job)["error"] == "vin_ephemeral_state_lost"
    assert_disk_deidentified(disk)


def test_default_cache_capacity_reclaims_sqlite_freelist_without_losing_vin_routing(private_stores) -> None:
    _root, disk = private_stores
    job_id = start()
    finish(job_id)
    if shutil.disk_usage(disk).free < 1024 * 1024 * 1024:
        pytest.skip("Default-cap synthetic SQLite pressure needs 1 GiB of isolated temporary disk headroom")
    with general._db() as connection:
        connection.execute("CREATE TABLE synthetic_pressure(payload BLOB)")
        connection.execute(
            "INSERT INTO synthetic_pressure(payload) VALUES(zeroblob(?))", (general.MAX_CORPUS_BYTES + 65536,)
        )
        connection.commit()
        connection.execute("DELETE FROM synthetic_pressure")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert general._cache_size() > general.MAX_CORPUS_BYTES
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] > 0

        general._prune(connection)

        assert general._cache_size() <= general.MAX_CORPUS_BYTES
    assert general.research_status(job_id)["ok"]
    assert api.j1_research_vin(VIN, "synthetic-start-key")["job_id"] == job_id
    assert_disk_deidentified(disk)


def test_same_key_different_vin_conflicts_without_mutating_original(private_stores) -> None:
    root, disk = private_stores
    original = start()
    conflict = api.j1_research_vin(OTHER, "synthetic-start-key")
    assert conflict["error"]["code"] == "idempotency_conflict"
    with store.connect(original) as connection:
        assert store.metadata(connection)["vin"] == VIN
    assert [path.name for path in root.iterdir() if store.IDENTIFIER.fullmatch(path.name)] == [original]
    assert len(queue_rows()) == 1
    assert_disk_deidentified(disk)


def test_new_start_honors_general_queue_busy_slot(private_stores) -> None:
    root, disk = private_stores
    original = start()
    result = api.j1_research_vin(OTHER, "another-synthetic-key")
    assert result["error"]["code"] == "j1_busy"
    assert [path.name for path in root.iterdir() if store.IDENTIFIER.fullmatch(path.name)] == [original]
    assert_disk_deidentified(disk)


def test_initialization_failure_rolls_back_queue_and_removes_partial_files(private_stores, monkeypatch) -> None:
    root, disk = private_stores

    def fail(path: Path, *_args: object) -> None:
        (path / "partial").write_text(VIN)
        raise store.VinJobError("initialization_failed")

    monkeypatch.setattr(store, "initialize", fail)
    result = api.j1_research_vin(VIN, "synthetic-start-key")
    assert result["error"]["code"] == "initialization_failed"
    assert not any(store.IDENTIFIER.fullmatch(path.name) for path in root.iterdir())
    assert queue_rows() == []
    assert_disk_deidentified(disk)


def test_queue_commit_failure_removes_initialized_private_state(private_stores, monkeypatch) -> None:
    root, disk = private_stores
    original = general._db

    class FailCommit:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        def commit(self) -> None:
            raise sqlite3.OperationalError("synthetic_commit_failure")

    @contextmanager
    def failed_db(*, readonly: bool = False):
        with original(readonly=readonly) as connection:
            yield connection if readonly else FailCommit(connection)

    monkeypatch.setattr(general, "_db", failed_db)
    result = api.j1_research_vin(VIN, "synthetic-start-key")
    assert result["error"]["code"] == "vin_store_unavailable"
    assert not any(store.IDENTIFIER.fullmatch(path.name) for path in root.iterdir())
    assert queue_rows() == []
    assert_disk_deidentified(disk)


def test_add_queries_queue_commit_failure_keeps_completed_private_state(private_stores, monkeypatch) -> None:
    _root, disk = private_stores
    job_id = start()
    with store.connect(job_id, transaction=True) as connection:
        current = store.metadata(connection)
        current.update(collection_status="completed", analysis_status="ready_partial", stop_reason="completed_test")
        store.write_metadata(connection, current)
        connection.execute("UPDATE queries SET status='done'")
    store.set_stub(job_id, "completed")
    with store.connect(job_id) as connection:
        metadata_before = store.metadata(connection)
        queries_before = [dict(row) for row in connection.execute("SELECT * FROM queries ORDER BY id")]
    queue_before = queue_rows()
    original = general._db
    commits = []

    class FailCommit:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        def commit(self) -> None:
            commits.append(True)
            raise sqlite3.OperationalError("synthetic_commit_failure " + VIN)

    @contextmanager
    def failed_db(*, readonly: bool = False):
        with original(readonly=readonly) as connection:
            yield connection if readonly else FailCommit(connection)

    monkeypatch.setattr(general, "_db", failed_db)
    result = api.research_add_queries(job_id, ["Synthetic extra source"])
    assert result == store.error("vin_store_unavailable", job_id)
    assert commits == [True]
    with store.connect(job_id) as connection:
        assert store.metadata(connection) == metadata_before
        assert [dict(row) for row in connection.execute("SELECT * FROM queries ORDER BY id")] == queries_before
    assert queue_rows() == queue_before
    assert_disk_deidentified(disk)


def test_disk_cache_is_rejected_as_private_vin_storage(private_stores, monkeypatch, tmp_path) -> None:
    invalid = tmp_path / "persistent-vin"
    invalid.mkdir(mode=0o700)
    if store._is_tmpfs(invalid):
        pytest.skip("pytest disk fixture is unexpectedly on tmpfs")
    monkeypatch.setenv("AUTOSTOP_J1_VIN_CACHE_DIR", str(invalid))
    result = api.j1_research_vin(VIN, "synthetic-start-key")
    assert result["error"]["code"] == "vin_tmpfs_required"
    assert list(invalid.iterdir()) == []


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o707])
def test_private_root_permissions_are_required(private_stores, mode) -> None:
    root, _disk = private_stores
    root.chmod(mode)
    try:
        result = api.j1_research_vin(VIN, "synthetic-start-key")
        assert result["error"]["code"] == "vin_store_permissions_invalid"
        assert list(root.iterdir()) == []
    finally:
        root.chmod(0o700)


def test_root_and_ancestor_symlinks_are_rejected(private_stores, monkeypatch) -> None:
    root, _disk = private_stores
    actual = root / "actual"
    actual.mkdir(mode=0o700)
    child = actual / "child"
    child.mkdir(mode=0o700)
    link = root / "link"
    link.symlink_to(actual, target_is_directory=True)
    for target in (link, link / "child"):
        monkeypatch.setenv("AUTOSTOP_J1_VIN_CACHE_DIR", str(target))
        result = api.j1_research_vin(VIN, "synthetic-start-key")
        assert result["error"]["code"] == "vin_store_permissions_invalid"
    assert list(child.iterdir()) == []


def test_wrong_root_owner_is_rejected(private_stores, monkeypatch) -> None:
    root, _disk = private_stores
    uid = os.geteuid()
    monkeypatch.setattr(store.os, "geteuid", lambda: uid + 1)
    result = api.j1_research_vin(VIN, "synthetic-start-key")
    assert result["error"]["code"] == "vin_store_permissions_invalid"
    assert list(root.iterdir()) == []


def test_lock_symlink_never_writes_target(private_stores) -> None:
    root, _disk = private_stores
    target = root / "sentinel"
    target.write_text("unchanged")
    (root / "start.lock").symlink_to(target)
    result = api.j1_research_vin(VIN, "synthetic-start-key")
    assert result["ok"] is False
    assert target.read_text() == "unchanged"


@pytest.mark.parametrize("mode", [0o644, 0o640])
def test_database_read_rejects_nonprivate_permissions(private_stores, mode) -> None:
    root, _disk = private_stores
    job_id = start()
    database = root / job_id / "research.sqlite3"
    database.chmod(mode)
    try:
        result = api.research_status(job_id)
        assert result["error"]["code"] == "vin_store_permissions_invalid"
    finally:
        database.chmod(0o600)


def test_database_symlink_is_rejected_without_touching_target(private_stores) -> None:
    root, _disk = private_stores
    job_id = start()
    database = root / job_id / "research.sqlite3"
    actual = root / "database-sentinel"
    database.rename(actual)
    before = actual.read_bytes()
    database.symlink_to(actual)
    result = api.research_status(job_id)
    assert result["error"]["code"] == "vin_store_permissions_invalid"
    assert actual.read_bytes() == before


def test_lost_private_directory_cannot_resume_from_persistent_stub(private_stores) -> None:
    root, disk = private_stores
    job_id = start()
    store._delete_job(root, job_id)
    result = api.research_status(job_id)
    assert result["error"]["code"] == "vin_ephemeral_state_lost"
    row = queue_rows()[0]
    assert (row["status"], row["error"]) == ("failed", "vin_ephemeral_state_lost")
    assert not (root / job_id).exists()
    assert_disk_deidentified(disk)


def test_lost_database_does_not_create_empty_replacement(private_stores) -> None:
    root, disk = private_stores
    job_id = start()
    database = root / job_id / "research.sqlite3"
    database.unlink()
    result = api.research_status(job_id)
    assert result["error"]["code"] == "vin_ephemeral_state_lost"
    assert not database.exists()
    assert queue_rows()[0]["status"] == "failed"
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("actor", ["worker", "reader"])
def test_private_expiry_survives_an_operation_already_in_progress(private_stores, monkeypatch, actor) -> None:
    from autostop_manager import j1_vin_worker as worker

    root, disk = private_stores
    job = start()
    with store.connect(job) as db:
        expires = store.metadata(db)["expires_at"]
    markers = []

    def expire() -> None:
        monkeypatch.setattr(store.time, "time", lambda: expires)
        store.prune()
        assert not (root / job).exists()
        markers.append(queue_rows()[0])
        assert markers[0]["error"] == "vin_job_expired"

    if actor == "worker":
        with general._db() as db:
            assert general._claim_job(db) == job
        monkeypatch.setattr(worker, "_collect_search", lambda *_: expire())
        worker.run_job(job)
    else:
        original = store.job_directory

        def open_after_expiry(job_id: str) -> Path:
            expire()
            return original(job_id)

        monkeypatch.setattr(store, "job_directory", open_after_expiry)
        assert api.research_status(job) == store.error("vin_job_expired", job)
    assert len(markers) == 1 and queue_rows() == markers
    assert general.research_status(job) == store.error("vin_job_expired", job)
    assert not (root / job).exists()
    assert_disk_deidentified(disk)


def test_cleanup_records_expiry_before_missing_files_can_be_read_as_loss(private_stores, monkeypatch) -> None:
    root, disk = private_stores
    job = start()
    with store.connect(job) as db:
        expires = store.metadata(db)["expires_at"]
    monkeypatch.setattr(store.time, "time", lambda: expires)
    remove = store._delete_job
    reads = []

    def remove_and_read(parent: Path, job_id: str) -> None:
        remove(parent, job_id)
        reads.append(api.research_status(job_id))

    monkeypatch.setattr(store, "_delete_job", remove_and_read)
    store.prune()
    assert reads == [store.error("vin_job_expired", job)]
    assert queue_rows()[0]["error"] == "vin_job_expired"
    assert not (root / job).exists()
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("queue_failure", ["write", "read"])
def test_expired_files_are_removed_even_if_the_queue_is_unavailable(private_stores, monkeypatch, queue_failure) -> None:
    root, disk = private_stores
    job = start()
    finish(job)
    fresh = start("another-synthetic-key", OTHER)
    with store.connect(job) as db:
        expires = store.metadata(db)["expires_at"]
    monkeypatch.setattr(store.time, "time", lambda: expires)

    def busy(*_args, **_kwargs) -> None:
        raise sqlite3.OperationalError("temporary lock")

    with monkeypatch.context() as outage:
        if queue_failure == "write":
            outage.setattr(store, "set_stub", busy)
        else:
            outage.setattr(general, "_db", busy)
        store.prune()
    assert not (root / job).exists()
    assert (root / fresh / "research.sqlite3").is_file()
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("status", ["queued", "completed"])
def test_receipt_scan_skips_a_different_job_that_just_expired(private_stores, monkeypatch, status) -> None:
    root, disk = private_stores
    job = start()
    if status == "completed":
        finish(job)
    with store.connect(job) as db:
        expires = store.metadata(db)["expires_at"]
    scan = store.find_receipt

    def scan_later(*args) -> str:
        monkeypatch.setattr(store.time, "time", lambda: expires)
        return scan(*args)

    monkeypatch.setattr(store, "find_receipt", scan_later)
    fresh = start("another-synthetic-key", OTHER)
    assert fresh != job and (root / fresh / "research.sqlite3").is_file()
    assert not (root / job).exists()
    assert general.research_status(job) == store.error("vin_job_expired", job)
    assert start("another-synthetic-key", OTHER) == fresh
    assert_disk_deidentified(disk)


def test_busy_metadata_does_not_imply_private_state_loss(private_stores) -> None:
    root, disk = private_stores
    job = start()
    before = queue_rows()
    with store.connect(job) as reader, closing(store._database(root / job)) as writer:
        reader.execute("PRAGMA busy_timeout=0")
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError) as busy:
            store.metadata(reader)
        assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        writer.rollback()
        assert store.metadata(reader)["vin"] == VIN
    assert queue_rows() == before
    assert api.research_status(job)["ok"]
    assert_disk_deidentified(disk)


def test_expiry_removes_database_fts_journals_and_nested_outputs(private_stores) -> None:
    root, disk = private_stores
    job_id = start()
    job_path = root / job_id
    with store.connect(job_id, transaction=True) as connection:
        current = store.metadata(connection)
        document_id = "a" * 32
        connection.execute(
            "INSERT INTO documents(id,url,source_class,source_tier,source_basis) VALUES(?,?,?,?,?)",
            (document_id, "https://example.org/" + VIN, "unknown", "unclassified", "test"),
        )
        api.ingest_pages(connection, current, document_id, [{"page": 1, "text": VIN + " synthetic source"}])
        current["expires_at"] = time.time() - 1
        store.write_metadata(connection, current)
    for name in ("research.sqlite3-wal", "research.sqlite3-shm", "research.sqlite3-journal", "source.pdf"):
        path = job_path / name
        path.write_bytes(VIN.encode())
        path.chmod(0o600)
    nested = job_path / "parser-temp"
    nested.mkdir(mode=0o700)
    (nested / "page.png").write_bytes(b"synthetic output")
    store.prune()
    assert not job_path.exists()
    assert queue_rows()[0]["error"] == "vin_job_expired"
    assert_disk_deidentified(disk)


def test_prune_closes_sqlite_connections_even_for_live_job(private_stores, monkeypatch) -> None:
    job_id = start()
    opened: list[Any] = []
    original = store._database

    class Tracked:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection
            self.closed = False

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        def __enter__(self) -> Any:
            return self.connection.__enter__()

        def __exit__(self, *_args: object) -> Any:
            return self.connection.__exit__(*_args)

        def close(self) -> None:
            self.closed = True
            self.connection.close()

    def tracked_database(path: Path, **kwargs: Any) -> Any:
        tracked = Tracked(original(path, **kwargs))
        opened.append(tracked)
        return tracked

    monkeypatch.setattr(store, "_database", tracked_database)
    try:
        store.prune()
        assert len(opened) == 1
        assert opened[0].closed is True
    finally:
        for connection in opened:
            connection.close()
    assert api.research_status(job_id)["ok"] is True


def test_transaction_error_rolls_back_private_mutation(private_stores) -> None:
    job_id = start()
    with pytest.raises(RuntimeError, match="rollback-test"):
        with store.connect(job_id, transaction=True) as connection:
            current = store.metadata(connection)
            current["revision"] = 999
            store.write_metadata(connection, current)
            raise RuntimeError("rollback-test")
    with store.connect(job_id) as connection:
        assert store.metadata(connection)["revision"] == 0


def test_capacity_failure_cannot_commit_partial_private_state(private_stores, monkeypatch) -> None:
    job_id = start()

    def exhausted(*_args: object) -> None:
        raise store.VinJobError("vin_storage_limit_reached")

    monkeypatch.setattr(store, "check_capacity", exhausted)
    with pytest.raises(store.VinJobError, match="vin_storage_limit_reached"):
        with store.connect(job_id, transaction=True) as connection:
            current = store.metadata(connection)
            current["revision"] = 123
            store.write_metadata(connection, current)
    with store.connect(job_id) as connection:
        assert store.metadata(connection)["revision"] == 0


def test_disabled_start_does_not_create_private_state(private_stores, monkeypatch) -> None:
    root, disk = private_stores
    monkeypatch.setenv("AUTOSTOP_J1_VIN_RESEARCH_ENABLED", "0")
    result = api.j1_research_vin(VIN, "synthetic-start-key")
    assert result["error"]["code"] == "vin_research_disabled"
    assert list(root.iterdir()) == []
    assert not disk.exists()


def test_tmpfs_connection_is_closed_after_normal_context(private_stores) -> None:
    job_id = start()
    with store.connect(job_id) as connection:
        assert store.metadata(connection)["vin"] == VIN
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connection.execute("SELECT 1")
    root, _disk = private_stores
    assert stat.S_ISDIR((root / job_id).stat().st_mode)


def test_expiry_during_transaction_prevents_commit(private_stores, monkeypatch) -> None:
    clock = [time.time()]
    monkeypatch.setattr(store.time, "time", lambda: clock[0])
    job_id = start()
    with store.connect(job_id) as connection:
        expiry = store.metadata(connection)["expires_at"]
    with pytest.raises(store.VinJobError, match="vin_job_expired"):
        with store.connect(job_id, transaction=True) as connection:
            current = store.metadata(connection)
            current["revision"] = 987
            store.write_metadata(connection, current)
            clock[0] = expiry + 1
    clock[0] = expiry - 60
    with store.connect(job_id) as connection:
        assert store.metadata(connection)["revision"] == 0


def test_corrupt_metadata_cannot_retain_expired_private_artifacts(private_stores) -> None:
    root, disk = private_stores
    job_id = start()
    job_path = root / job_id
    connection = sqlite3.connect(job_path / "research.sqlite3")
    try:
        connection.execute("UPDATE metadata SET payload='{' WHERE id=1")
        connection.commit()
    finally:
        connection.close()
    stale = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")
    with general._db() as connection:
        connection.execute("UPDATE jobs SET created_at=? WHERE id=?", (stale, job_id))
        connection.commit()
    (job_path / "remaining.pdf").write_bytes(VIN.encode())
    store.prune()
    assert not job_path.exists()
    assert queue_rows()[0]["status"] == "failed"
    assert_disk_deidentified(disk)


@pytest.mark.parametrize("expiry", [float("inf"), float("-inf"), float("nan"), pytest.param(10**400, id="oversized")])
def test_invalid_expiry_is_lost_state_and_uses_stale_cleanup(private_stores, expiry) -> None:
    root, disk = private_stores
    job_id = start()
    path = root / job_id
    connection = sqlite3.connect(path / "research.sqlite3")
    try:
        current = json.loads(connection.execute("SELECT payload FROM metadata WHERE id=1").fetchone()[0])
        current["expires_at"] = expiry
        connection.execute("UPDATE metadata SET payload=? WHERE id=1", (json.dumps(current),))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(store.VinJobError, match="vin_ephemeral_state_lost"):
        with store.connect(job_id):
            pass
    stale = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")
    with general._db() as connection:
        connection.execute("UPDATE jobs SET created_at=? WHERE id=?", (stale, job_id))
        connection.commit()
    (path / "remaining.pdf").write_bytes(VIN.encode())
    store.prune()
    assert not path.exists()
    assert_disk_deidentified(disk)


def test_unrelated_lost_private_state_does_not_block_new_start(private_stores) -> None:
    root, disk = private_stores
    lost_job = start()
    (root / lost_job / "research.sqlite3").unlink()
    result = api.research_status(lost_job)
    assert result["error"]["code"] == "vin_ephemeral_state_lost"
    next_job = api.j1_research_vin(OTHER, "synthetic-fresh-start")
    assert next_job["ok"] is True, next_job
    assert next_job["job_id"] != lost_job
    rows = {row["id"]: row for row in queue_rows()}
    assert rows[lost_job]["status"] == "failed"
    assert rows[next_job["job_id"]]["status"] == "queued"
    assert_disk_deidentified(disk)
