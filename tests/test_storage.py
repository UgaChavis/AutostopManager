from __future__ import annotations

import json
import sqlite3

import pytest

from autostop_manager import storage as storage_module
from autostop_manager.storage import StoreState


def _insert_store_conductor_run(
    store: StoreState,
    *,
    status: str,
    checkpoint: dict | str,
    external_step_status: str | None = None,
) -> None:
    store.initialize()
    now = storage_module._now()
    checkpoint_json = checkpoint if isinstance(checkpoint, str) else json.dumps(checkpoint)
    with store.connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO manager_runs (intent, workflow_id, status, checkpoint_json, started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("store_quote_conductor", "store_quote_conductor", status, checkpoint_json, now, now),
        )
        if external_step_status is not None:
            conn.execute(
                """
                INSERT INTO manager_run_external_steps
                    (run_id, step_id, connector, action, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cursor.lastrowid, "legacy-step", "telegram", "send", external_step_status, now, now),
            )


def test_run_reads_use_committed_snapshot_without_migration_during_write(tmp_path, monkeypatch):
    store = StoreState(tmp_path / "memory.sqlite3")
    _insert_store_conductor_run(store, status="executing", checkpoint={})
    with store.connect() as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE manager_runs SET summary='uncommitted' WHERE id = 1")

        def unexpected_migration(_store):
            pytest.fail("an initialized schema needs no migration on reads")

        monkeypatch.setattr(StoreState, "initialize", unexpected_migration)
        assert store.get_manager_run(1)["item"]["summary"] == ""
        assert store.list_manager_runs(include_events=True)["items"][0]["summary"] == ""
        assert store.list_active_manager_runs()["items"][0]["id"] == 1


def test_run_reads_repair_existing_schema_when_needed(tmp_path):
    store = StoreState(tmp_path / "memory.sqlite3")
    _insert_store_conductor_run(store, status="executing", checkpoint={})
    with store.connect() as conn:
        conn.execute("DROP INDEX idx_manager_runs_idempotency")

    assert store.get_manager_run(1)["ok"] is True
    with store.connect() as conn:
        assert conn.execute("SELECT name FROM sqlite_schema WHERE name = 'idx_manager_runs_idempotency'").fetchone()


def test_store_checkpoint_reads_and_commits_without_schema_work(tmp_path, monkeypatch):
    store = StoreState(tmp_path / "memory.sqlite3")
    store.initialize()
    first = store.commit_store_checkpoint(
        stream="store_digest",
        cursor="cursor",
        last_success_at="2026-12-09T01:00:00Z",
        compact_refs=[],
        expected_state_version=0,
    )
    statements: list[list[str]] = []
    connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        statements.append([])
        connection.set_trace_callback(statements[-1].append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    checkpoint = store.get_store_checkpoint()
    saved = store.commit_store_checkpoint(
        stream="store_digest",
        cursor=checkpoint["cursor"],
        last_success_at="2026-12-09T01:01:00Z",
        compact_refs=checkpoint["compact_refs"],
        expected_state_version=checkpoint["state_version"],
    )

    assert first["ok"] and saved["ok"]
    assert saved["last_success_at"] == "2026-12-09T01:01:00Z"
    assert len(statements) == 2
    read_sql, write_sql = ([sql.lstrip().upper() for sql in connection] for connection in statements)
    assert "BEGIN IMMEDIATE" not in read_sql
    assert write_sql.count("BEGIN IMMEDIATE") == 1
    assert sum(sql.startswith("SELECT ") for sql in read_sql + write_sql) == 2
    assert not any(sql.startswith(("CREATE ", "ALTER ", "PRAGMA TABLE_INFO")) for sql in read_sql + write_sql)


@pytest.mark.parametrize("repair_on_write", [False, True])
def test_store_checkpoint_repairs_legacy_schema_preserving_pending_and_degraded_state(
    tmp_path, monkeypatch, repair_on_write
):
    store = StoreState(tmp_path / "memory.sqlite3")
    saved = store.commit_store_checkpoint(
        stream="store_digest",
        cursor="committed-cursor",
        last_success_at="2026-12-09T01:00:00Z",
        compact_refs=[],
        expected_state_version=0,
    )
    pending = store.record_store_checkpoint_pending(
        stream="store_digest",
        next_cursor="pending-cursor",
        compact_refs=[],
        baseline=False,
        expected_state_version=saved["state_version"],
        request_cursor="saved-request",
        snapshot_at="2026-12-09T01:01:00Z",
        delivery_token="a" * 64,
    )
    failed = store.record_store_checkpoint_failure(
        stream="store_digest", error_code="store_read_failed", expected_state_version=pending["state_version"]
    )
    assert saved["ok"] and pending["ok"] and failed["ok"]
    with store.connect() as conn:
        conn.execute("ALTER TABLE store_checkpoints DROP COLUMN last_ack_was_final")

    calls = []
    initialize = StoreState.initialize

    def repair(current):
        calls.append(current.path)
        initialize(current)

    monkeypatch.setattr(StoreState, "initialize", repair)
    assert store.read_store_checkpoint()["error"] == "store_checkpoint_schema_unavailable"
    assert calls == []
    expected_version = failed["state_version"]
    expected_error = "store_read_failed"
    if repair_on_write:
        expected_error = "store_timeout_or_network_error"
        result = store.record_store_checkpoint_failure(
            stream="store_digest", error_code=expected_error, expected_state_version=expected_version
        )
        assert result["ok"]
        expected_version += 1

    checkpoint = store.get_store_checkpoint()
    assert calls == [store.path]
    assert checkpoint["cursor"] == saved["cursor"]
    assert checkpoint["last_success_at"] == saved["last_success_at"]
    assert checkpoint["pending_cursor"] == pending["pending_cursor"]
    assert checkpoint["pending_request_cursor"] == pending["pending_request_cursor"]
    assert checkpoint["pending_delivery_token"] == pending["pending_delivery_token"]
    assert checkpoint["last_attempt_status"] == "degraded"
    assert checkpoint["last_error_code"] == expected_error
    assert checkpoint["state_version"] == expected_version
    assert checkpoint["last_ack_was_final"] is False


def test_store_checkpoint_reads_committed_wal_and_does_not_repair_on_busy_write(tmp_path, monkeypatch):
    store = StoreState(tmp_path / "memory.sqlite3")
    initial = store.commit_store_checkpoint(
        stream="store_digest",
        cursor="committed",
        last_success_at="2026-12-09T01:00:00Z",
        compact_refs=[],
        expected_state_version=0,
    )
    connect = sqlite3.connect

    def nonblocking_connect(*args, **kwargs):
        return connect(*args, timeout=0, **kwargs)

    def unexpected_migration(_store):
        pytest.fail("database contention must not invoke schema repair")

    with store.connect() as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE store_checkpoints SET cursor = 'uncommitted'")
        monkeypatch.setattr(sqlite3, "connect", nonblocking_connect)
        monkeypatch.setattr(StoreState, "initialize", unexpected_migration)

        checkpoint = store.get_store_checkpoint()
        assert checkpoint["cursor"] == initial["cursor"]
        with pytest.raises(sqlite3.OperationalError) as locked:
            store.record_store_checkpoint_failure(
                stream="store_digest", error_code="store_read_failed", expected_state_version=initial["state_version"]
            )
        assert locked.value.sqlite_errorcode == sqlite3.SQLITE_BUSY


def test_store_quote_conductor_release_readiness_is_aggregate_and_read_only(tmp_path):
    db_path = tmp_path / "memory.sqlite3"
    store = StoreState(db_path)
    store.initialize()
    before = db_path.read_bytes()

    ready = store.store_quote_conductor_release_readiness()

    assert ready == {
        "ok": True,
        "format": "store_quote_conductor_release_readiness_v1",
        "read_only": True,
        "active_total": 0,
        "legacy_active_total": 0,
        "active_by_status": {},
        "active_by_phase": {},
        "legacy_by_phase": {},
        "runs_with_external_steps": 0,
        "pending_external_steps": 0,
        "legacy_checkpoint_count": 0,
        "blocking_reasons": [],
    }
    assert db_path.read_bytes() == before


def test_store_quote_conductor_release_readiness_blocks_active_legacy_state(tmp_path):
    store = StoreState(tmp_path / "memory.sqlite3")
    _insert_store_conductor_run(
        store,
        status="external_wait",
        checkpoint={"phase": "clarifying", "telegram_context_hash": "a" * 64},
        external_step_status="pending",
    )

    result = store.store_quote_conductor_release_readiness()

    assert result["ok"] is False
    assert result["active_total"] == result["legacy_active_total"] == 1
    assert result["active_by_status"] == {"external_wait": 1}
    assert result["legacy_by_phase"] == {"clarifying": 1}
    assert result["runs_with_external_steps"] == result["pending_external_steps"] == 1
    assert result["legacy_checkpoint_count"] == 1
    assert result["blocking_reasons"] == [
        "legacy_store_quote_conductor_active_runs",
        "legacy_store_quote_conductor_external_wait_runs",
        "legacy_store_quote_conductor_checkpoints",
        "legacy_store_quote_conductor_external_steps",
    ]


def test_store_quote_conductor_release_readiness_accepts_current_and_terminal_legacy_runs(tmp_path):
    store = StoreState(tmp_path / "memory.sqlite3")
    _insert_store_conductor_run(store, status="planned", checkpoint={"phase": "new"})
    _insert_store_conductor_run(store, status="completed", checkpoint={"phase": "clarifying"})

    result = store.store_quote_conductor_release_readiness()

    assert result["ok"] is True
    assert result["active_total"] == 1
    assert result["active_by_phase"] == {"new": 1}


def test_store_quote_conductor_release_readiness_blocks_a_malformed_active_checkpoint(tmp_path):
    store = StoreState(tmp_path / "memory.sqlite3")
    _insert_store_conductor_run(store, status="executing", checkpoint="not-json")

    result = store.store_quote_conductor_release_readiness()

    assert result["ok"] is False
    assert result["legacy_by_phase"] == {"missing": 1}
    assert result["legacy_checkpoint_count"] == 1
    assert "legacy_store_quote_conductor_checkpoints" in result["blocking_reasons"]


def test_store_quote_conductor_release_readiness_fails_closed_without_a_database(tmp_path):
    path = tmp_path / "missing.sqlite3"

    result = StoreState(path).store_quote_conductor_release_readiness()

    assert result == {
        "ok": False,
        "read_only": True,
        "error": "store_quote_conductor_release_database_unavailable",
        "blocking_reasons": ["store_quote_conductor_release_database_unavailable"],
    }
    assert not path.exists()


def test_store_connect_context_closes_connection(tmp_path):
    store = StoreState(tmp_path / "memory.sqlite3")

    with store.connect() as conn:
        conn.execute("SELECT 1").fetchone()

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
