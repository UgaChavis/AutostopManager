"""Content-free, bridge-owned durable work Telegram intake and execution ledger.

Only the bridge opens this database. Wake and agents use the authenticated bridge
socket; they never receive database credentials or write SQLite themselves.
Message bodies, media, display names and arbitrary diagnostic text are not part
of this schema. Exact locators and fixed state/error codes survive restarts.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

INBOX_SCHEMA_VERSION = 9
SUPPORTED_INBOX_SCHEMA_VERSIONS = (1, 2, 3, 4, 5, 6, 7, 8, 9)
WORKER_PROTOCOL_VERSION = 3
REQUEST_DEADLINE_SECONDS = 1200
MAX_PENDING_GUIDANCE = 32
_ADMISSION_GAP_REASONS = ("capacity", "inbound_capture_failed")
_LEGACY_ACCOUNT_STATE_TABLES = frozenset(
    {
        "boundary_holds",
        "checkpoints",
        "client_controls",
        "duty_windows",
        "effects",
        "events",
        "gaps",
        "global_slot",
        "jobs",
        "nonclient_sources",
        "outgoing_observations",
        "owner_role_epochs",
        "owner_routes",
        "peer_threads",
        "peers",
        "reconciliation_cursor",
    }
)

EVENT_PATTERN = re.compile(r"inbound-([1-9][0-9]{0,39})")
JOB_PATTERN = re.compile(r"job-[a-f0-9]{32}")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
SHA256_PATTERN = re.compile(r"[a-f0-9]{64}")
REVISION_PATTERN = re.compile(r"[a-f0-9]{40}")
CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,95}")
OUTCOMES = frozenset({"answered", "awaiting_client", "handoff", "no_reply_needed"})
NO_REPLY_REASONS = frozenset(
    {
        "duplicate",
        "spam",
        "reaction_only",
        "already_answered",
        "not_actionable",
        "human_answered",
        "paused",
        "human_takeover",
    }
)
EFFECT_KINDS = frozenset({"ack", "result", "clarification", "handoff", "mutation"})
ACTIVE_STATES = frozenset({"claimed", "start_intent", "running", "needs_review"})


class InboxError(ValueError):
    """A fixed, content-free failure suitable for the private bridge protocol."""


def receipt_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise InboxError("idempotency_state_invalid")
    return values


def checked_receipts(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict) or any(not isinstance(value, dict) for value in payload.values()):
        raise InboxError("idempotency_state_invalid")
    return payload


def checked_transport_rows(rows: sqlite3.Cursor) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for key, raw, peer_id, message_id in rows:
        if not isinstance(key, str) or key in records or not isinstance(raw, str):
            raise InboxError("inbox_receipt_store_invalid")
        try:
            entry = json.loads(raw, object_pairs_hook=receipt_fields)
        except ValueError as exc:
            raise InboxError("inbox_receipt_store_invalid") from exc
        if not isinstance(entry, dict) or any(
            entry.get(name) != value
            or (value is not None and (type(value) is not int or type(entry.get(name)) is not int))
            for name, value in (("peer_id", peer_id), ("message_id", message_id))
        ):
            raise InboxError("inbox_receipt_store_invalid")
        records[key] = entry
    return records


@dataclass(frozen=True)
class InboundReference:
    sequence: int
    peer_id: int
    message_id: int
    received_at: str


def _positive(value: Any, code: str) -> int:
    if type(value) is not int or value < 1 or value > 9223372036854775807:
        raise InboxError(code)
    return value


def _token(value: Any, code: str) -> str:
    if not isinstance(value, str) or TOKEN_PATTERN.fullmatch(value) is None:
        raise InboxError(code)
    return value


def _code(value: Any) -> str:
    if not isinstance(value, str) or CODE_PATTERN.fullmatch(value) is None:
        raise InboxError("inbox_reason_invalid")
    return value


def _health_incident_cause(component: str, error_code: str | None) -> str | None:
    if error_code is None:
        return None
    prefix = component + "_"
    return error_code if error_code.startswith(prefix) else prefix + error_code


def _timestamp(value: str | datetime) -> str:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(parsed, datetime) or parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, TypeError, OverflowError) as exc:
        raise InboxError("inbox_timestamp_invalid") from exc


def _require_private_inbox_parent(path: Path) -> None:
    parent = path.parent
    try:
        info = parent.lstat()
        if (
            parent in {Path("/"), Path("/tmp"), Path("/var/lib")}
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or parent.resolve(strict=True) != parent
        ):
            raise InboxError("inbox_directory_invalid")
    except (OSError, RuntimeError):
        raise InboxError("inbox_directory_invalid") from None


def acquire_inbox_writer_lock(path: Path) -> int:
    """Open the shared writer lock. The caller owns the returned descriptor."""
    path = Path(path).absolute()
    _require_private_inbox_parent(path)
    fd = None
    try:
        fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise InboxError("inbox_writer_active")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, 0o600)
        return fd
    except (OSError, InboxError):
        if fd is not None:
            os.close(fd)
        raise InboxError("inbox_writer_active") from None


def _duplicate_inbox_writer_lock(path: Path, writer_lock_fd: int) -> int:
    """Retain the caller's canonical lock without opening a second lock file."""
    _require_private_inbox_parent(path)
    fd = None
    try:
        if type(writer_lock_fd) is not int or writer_lock_fd < 0:
            raise InboxError("inbox_writer_active")
        fd = os.dup(writer_lock_fd)
        info = os.fstat(fd)
        canonical = Path(str(path) + ".lock").lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or not os.path.samestat(info, canonical)
        ):
            raise InboxError("inbox_writer_active")
        # This checks the same open file description, so an already held
        # exclusive flock stays in force for both descriptors.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (OSError, InboxError):
        if fd is not None:
            os.close(fd)
        raise InboxError("inbox_writer_active") from None


def read_work_account_binding(path: Path) -> tuple[int | None, bool]:
    """Read the account binding and detect unbound account state under the writer lock."""
    path = Path(path).absolute()
    _require_private_inbox_parent(path)
    file_sizes: dict[str, int] = {}
    try:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                info = Path(str(path) + suffix).lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise InboxError("inbox_file_invalid")
            file_sizes[suffix] = info.st_size
        if file_sizes.get("-journal") or (not file_sizes.get("") and file_sizes.get("-wal")):
            raise InboxError("inbox_open_failed")
        if not file_sizes.get(""):
            return None, False
        # A committed binding may still be in the WAL, so use SQLite's
        # regular read-only mode rather than treating the database as immutable.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            return _read_work_account_binding(db)
    except (OSError, sqlite3.Error):
        raise InboxError("inbox_open_failed") from None


def _read_work_account_binding(db: sqlite3.Connection) -> tuple[int | None, bool]:
    tables = {
        name: kind
        for name, kind in db.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table','view')")
        if not name.startswith("sqlite_")
    }
    if not tables:
        return None, False
    if tables.get("metadata") != "table":
        raise InboxError("inbox_schema_unsupported")
    rows = db.execute(
        "SELECT key,value FROM metadata WHERE key IN ('schema_version','work_account_peer_id')"
    ).fetchall()
    metadata = dict(rows)
    if len(metadata) != len(rows) or metadata.get("schema_version") not in {
        str(value) for value in SUPPORTED_INBOX_SCHEMA_VERSIONS
    }:
        raise InboxError("inbox_schema_unsupported")
    if "work_account_peer_id" in metadata:
        value = metadata["work_account_peer_id"]
        if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]{0,18}", value) is None:
            raise InboxError("inbox_work_account_invalid")
        return _positive(int(value), "inbox_work_account_invalid"), False

    if any(kind != "table" for kind in tables.values()):
        return None, True
    state_tables = tables.keys() - {"metadata", "health", "incidents"}
    if state_tables - _LEGACY_ACCOUNT_STATE_TABLES:
        return None, True
    # Only the whitelisted table names above can reach this query.
    if any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None for table in state_tables):
        return None, True
    has_incident_receipts = (
        "incidents" in tables
        and db.execute(
            "SELECT 1 FROM incidents WHERE opened_receipt IS NOT NULL OR recovery_receipt IS NOT NULL LIMIT 1"
        ).fetchone()
        is not None
    )
    return None, has_incident_receipts


class TelegramInbox:
    """One writer, persisted event identities, and one global execution lease."""

    def __init__(
        self,
        path: Path,
        *,
        max_open_events: int = 10000,
        retention_seconds: int = 7 * 24 * 3600,
        clock: Callable[[], datetime] | None = None,
        writer_lock_fd: int | None = None,
    ) -> None:
        _positive(max_open_events, "inbox_limit_invalid")
        _positive(retention_seconds, "inbox_retention_invalid")
        self.path = Path(path).absolute()
        self._max_open_events = max_open_events
        self._retention_seconds = retention_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._instruction_pair: tuple[str, str] | None = None
        self._lock_fd: int | None = None
        self._closed = False
        self._startup_writing = False
        self._secure_directory()
        self._acquire_writer(writer_lock_fd)
        try:
            self._db = sqlite3.connect(self.path, timeout=5)
            self._db.row_factory = sqlite3.Row
            self._validate_existing_schema()
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._create_schema()
            self._secure_files()
        except (OSError, sqlite3.Error, InboxError):
            self.close()
            raise InboxError("inbox_open_failed") from None

    def _secure_directory(self) -> None:
        parent = self.path.parent
        if parent in {Path("/"), Path("/tmp"), Path("/var/lib")}:
            raise InboxError("inbox_directory_invalid")
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if parent.resolve() != parent or parent.stat().st_uid != os.geteuid() or self.path.is_symlink():
            raise InboxError("inbox_directory_invalid")
        parent.chmod(0o700)

    def _acquire_writer(self, writer_lock_fd: int | None) -> None:
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        lock_fd = (
            acquire_inbox_writer_lock(self.path)
            if writer_lock_fd is None
            else _duplicate_inbox_writer_lock(self.path, writer_lock_fd)
        )
        self._lock_fd = lock_fd
        try:
            db_fd = os.open(self.path, flags, 0o600)
            try:
                os.fchmod(db_fd, 0o600)
            finally:
                os.close(db_fd)
        except OSError:
            os.close(lock_fd)
            self._lock_fd = None
            raise InboxError("inbox_writer_active") from None

    def _secure_files(self) -> None:
        for suffix in ("", "-wal", "-shm", ".lock"):
            file = Path(str(self.path) + suffix)
            if file.exists():
                if file.is_symlink() or file.stat().st_uid != os.geteuid():
                    raise InboxError("inbox_file_invalid")
                file.chmod(0o600)

    def _validate_existing_schema(self) -> None:
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone() is None:
            return
        version = self._db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
        if version is None or version[0] not in {str(value) for value in SUPPORTED_INBOX_SCHEMA_VERSIONS}:
            raise InboxError("inbox_schema_unsupported")

    def _create_schema(self) -> None:
        # executescript normally commits a pending transaction first. Begin
        # inside the script so defaults, DDL and the version migrate together.
        # Partial age indexes keep intake pruning from scanning recent history.
        with self._db:
            self._db.executescript(
                f"""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT OR IGNORE INTO metadata VALUES ('schema_version', '{INBOX_SCHEMA_VERSION}');
            INSERT OR IGNORE INTO metadata VALUES ('generation', '0');
            INSERT OR IGNORE INTO metadata VALUES ('duty_enabled', '0');
            INSERT OR IGNORE INTO metadata VALUES ('execution_paused', '0');
            INSERT OR IGNORE INTO metadata VALUES ('execution_revision', '1');
            INSERT OR IGNORE INTO metadata VALUES ('rejected_events', '0');
            CREATE TABLE IF NOT EXISTS peers (
                peer_id INTEGER PRIMARY KEY, context_revision INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
                state TEXT NOT NULL, revision INTEGER NOT NULL, lease TEXT NOT NULL,
                context_revision INTEGER NOT NULL, instruction_root TEXT NOT NULL,
                instruction_revision TEXT NOT NULL, thread_id TEXT, turn_id TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, outcome TEXT, reason_code TEXT
            );
            CREATE INDEX IF NOT EXISTS jobs_peer_state ON jobs(peer_id, state);
            CREATE INDEX IF NOT EXISTS jobs_review_peer ON jobs(peer_id) WHERE state='needs_review';
            CREATE INDEX IF NOT EXISTS jobs_retention_updated_at ON jobs(updated_at)
                WHERE state IN ('completed','released','retired','failed_waiting_input');
            CREATE TABLE IF NOT EXISTS events (
                sequence TEXT PRIMARY KEY, peer_id INTEGER NOT NULL REFERENCES peers(peer_id),
                message_id INTEGER NOT NULL, received_at TEXT NOT NULL, state TEXT NOT NULL,
                context_revision INTEGER NOT NULL, job_id TEXT REFERENCES jobs(job_id), completed_at TEXT,
                UNIQUE(peer_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS events_queue ON events(state, received_at);
            CREATE INDEX IF NOT EXISTS events_job ON events(job_id);
            CREATE INDEX IF NOT EXISTS events_open_peer_context ON events(peer_id,context_revision) WHERE state='open';
            CREATE INDEX IF NOT EXISTS events_retention_completed_at ON events(completed_at)
                WHERE completed_at IS NOT NULL;
            CREATE TABLE IF NOT EXISTS effects (
                effect_key TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                kind TEXT NOT NULL, context_revision INTEGER NOT NULL, effect_slot INTEGER NOT NULL, text_sha256 TEXT,
                peer_id INTEGER NOT NULL, reply_to_message_id INTEGER NOT NULL,
                receipt_key TEXT UNIQUE, sent_message_id INTEGER, verified INTEGER NOT NULL DEFAULT 0,
                attempted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, verified_at TEXT,
                UNIQUE(job_id, kind, context_revision, effect_slot)
            );
            CREATE TABLE IF NOT EXISTS duty_windows (
                window_id INTEGER PRIMARY KEY AUTOINCREMENT, opened_at TEXT NOT NULL,
                closed_at TEXT, recovered_at TEXT
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                peer_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, received_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gaps (
                peer_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
                received_at TEXT NOT NULL, reason_code TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS incidents (
                incident_id TEXT PRIMARY KEY, reason_code TEXT NOT NULL, opened_at TEXT NOT NULL,
                recovered_at TEXT, opened_receipt TEXT, recovery_receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS health (
                component TEXT PRIMARY KEY, state TEXT NOT NULL, error_code TEXT, incident_id TEXT
            );
            CREATE TABLE IF NOT EXISTS reconciliation_cursor (
                singleton INTEGER PRIMARY KEY CHECK (singleton=1), peer_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL, received_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS boundary_holds (
                sequence TEXT PRIMARY KEY REFERENCES events(sequence) ON DELETE CASCADE,
                reason_code TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS nonclient_sources (
                sequence TEXT PRIMARY KEY REFERENCES events(sequence) ON DELETE CASCADE,
                source_kind TEXT NOT NULL CHECK(source_kind IN ('bot','unknown')),
                duty_ambiguous INTEGER NOT NULL CHECK(duty_ambiguous IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS peer_threads (
                peer_id INTEGER PRIMARY KEY REFERENCES peers(peer_id),
                thread_id TEXT UNIQUE, creation_key TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL CHECK(state IN ('creating','ready','creation_unknown')),
                revision INTEGER NOT NULL, reviewed_turn_id TEXT
            );
            CREATE INDEX IF NOT EXISTS peer_threads_held_peer ON peer_threads(peer_id) WHERE state<>'ready';
            CREATE TABLE IF NOT EXISTS global_slot (
                job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                peer_id INTEGER NOT NULL UNIQUE REFERENCES peers(peer_id), lease TEXT NOT NULL,
                phase TEXT NOT NULL CHECK(phase IN ('claimed','start_intent','running','manual'))
            );
            CREATE TABLE IF NOT EXISTS owner_routes (
                sequence TEXT PRIMARY KEY REFERENCES events(sequence) ON DELETE CASCADE,
                receipt_id TEXT NOT NULL UNIQUE,
                job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                accepted_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS owner_role_epochs (
                peer_id INTEGER PRIMARY KEY, started_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outgoing_observations (
                peer_id INTEGER NOT NULL REFERENCES peers(peer_id), message_id INTEGER NOT NULL,
                observed_at TEXT NOT NULL, origin TEXT NOT NULL,
                PRIMARY KEY(peer_id,message_id)
            );
            CREATE TABLE IF NOT EXISTS client_controls (
                peer_id INTEGER PRIMARY KEY REFERENCES peers(peer_id), state TEXT NOT NULL,
                revision INTEGER NOT NULL, guidance_pending INTEGER NOT NULL DEFAULT 0,
                guidance_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS effects_peer_message ON effects(peer_id,sent_message_id);
            CREATE INDEX IF NOT EXISTS effects_peer_unknown ON effects(peer_id) WHERE attempted=1 AND verified=0;
                """
            )
            peer_columns = {row[1] for row in self._db.execute("PRAGMA table_info(peer_threads)")}
            if "reviewed_turn_id" not in peer_columns:
                self._db.execute("ALTER TABLE peer_threads ADD COLUMN reviewed_turn_id TEXT")
                # Completed manual recovery is durable evidence of explicit
                # review in schema 7. Never infer review from an empty ledger.
                old_job_columns = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
                if {"manual_recovery", "execution_proof"} <= old_job_columns:
                    self._db.execute(
                        "UPDATE peer_threads SET reviewed_turn_id=(SELECT turn_id FROM jobs "
                        "WHERE jobs.peer_id=peer_threads.peer_id AND jobs.thread_id=peer_threads.thread_id "
                        "AND jobs.state='completed' AND jobs.manual_recovery=1 "
                        "AND jobs.execution_proof IN ('failed','interrupted') AND jobs.turn_id IS NOT NULL "
                        "ORDER BY jobs.updated_at DESC,jobs.rowid DESC LIMIT 1)"
                    )
            slot_columns = {row[1] for row in self._db.execute("PRAGMA table_info(global_slot)")}
            if "singleton" in slot_columns:
                self._db.execute(
                    "CREATE TABLE global_slot_v8 (job_id TEXT PRIMARY KEY REFERENCES jobs(job_id), "
                    "peer_id INTEGER NOT NULL UNIQUE REFERENCES peers(peer_id), lease TEXT NOT NULL, "
                    "phase TEXT NOT NULL CHECK(phase IN ('claimed','start_intent','running','manual')))"
                )
                self._db.execute(
                    "INSERT INTO global_slot_v8 SELECT s.job_id,j.peer_id,s.lease,s.phase "
                    "FROM global_slot s JOIN jobs j ON j.job_id=s.job_id"
                )
                if (
                    self._db.execute("SELECT COUNT(*) FROM global_slot").fetchone()[0]
                    != self._db.execute("SELECT COUNT(*) FROM global_slot_v8").fetchone()[0]
                ):
                    raise InboxError("inbox_schema_invalid")
                self._db.execute("DROP TABLE global_slot")
                self._db.execute("ALTER TABLE global_slot_v8 RENAME TO global_slot")
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
            additions = {
                "deadline_at": "TEXT",
                "execution_revision": "INTEGER",
                "execution_proof": "TEXT",
                "proof_at": "TEXT",
                "context_mode": "TEXT NOT NULL DEFAULT 'legacy'",
                "manual_recovery": "INTEGER NOT NULL DEFAULT 0",
                "effects_review_required": "INTEGER NOT NULL DEFAULT 0",
            }
            for name, definition in additions.items():
                if name not in columns:
                    self._db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS jobs_effects_review_peer ON jobs(peer_id) WHERE effects_review_required=1"
            )
            event_columns = {row[1] for row in self._db.execute("PRAGMA table_info(events)")}
            if "content_revision" not in event_columns:
                self._db.execute("ALTER TABLE events ADD COLUMN content_revision INTEGER NOT NULL DEFAULT 0")
                self._db.execute("UPDATE events SET content_revision=context_revision")
            if "sender_kind_verified" not in event_columns:
                self._db.execute("ALTER TABLE events ADD COLUMN sender_kind_verified INTEGER NOT NULL DEFAULT 1")
                if int(self._meta("schema_version")) < 9:
                    self._db.execute("UPDATE events SET sender_kind_verified=0")
            effect_columns = {row[1] for row in self._db.execute("PRAGMA table_info(effects)")}
            if "event_coverage_sha256" not in effect_columns:
                # Never infer legacy receipt coverage from a possibly refreshed job.
                self._db.execute("ALTER TABLE effects ADD COLUMN event_coverage_sha256 TEXT")
            control_columns = {row[1] for row in self._db.execute("PRAGMA table_info(client_controls)")}
            if "guidance_count" not in control_columns:
                self._db.execute("ALTER TABLE client_controls ADD COLUMN guidance_count INTEGER NOT NULL DEFAULT 0")
                self._db.execute("UPDATE client_controls SET guidance_count=1 WHERE guidance_pending=1")
            self._migrate_failed_waiters()
            retention_index = self._db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='jobs_retention_updated_at'"
            ).fetchone()[0]
            if "failed_waiting_input" not in retention_index:
                self._db.execute("DROP INDEX jobs_retention_updated_at")
                self._db.execute(
                    "CREATE INDEX jobs_retention_updated_at ON jobs(updated_at) "
                    "WHERE state IN ('completed','released','retired','failed_waiting_input')"
                )
            self._db.execute(
                "UPDATE metadata SET value=? WHERE key='schema_version' AND value<>?",
                (str(INBOX_SCHEMA_VERSION), str(INBOX_SCHEMA_VERSION)),
            )

    def _migrate_failed_waiters(self) -> None:
        """Fence unresolved original contexts without reviving completed history.

        Old intake detached failed requests before claiming their replacement.
        Recover those exact earlier contexts; preserve an already assigned
        holder's lease, turn, execution proof and slot. Newest fences run first
        so overlapping legacy failures share one valid review owner.
        """
        legacy = list(
            self._db.execute(
                "SELECT job_id,peer_id,context_revision FROM jobs WHERE state='failed_waiting_input' "
                "AND execution_proof IS NOT 'not_started' ORDER BY context_revision DESC,created_at DESC,rowid DESC"
            )
        )
        for failed in legacy:
            affected = list(
                self._db.execute(
                    "SELECT sequence,job_id FROM events WHERE peer_id=? AND state='open' AND context_revision<=?",
                    (failed["peer_id"], failed["context_revision"]),
                )
            )
            if not affected:
                continue
            holders = set()
            for event in affected:
                holder = event["job_id"] or failed["job_id"]
                if event["job_id"] is None:
                    self._db.execute("UPDATE events SET job_id=? WHERE sequence=?", (holder, event["sequence"]))
                holders.add(holder)
            for holder in holders:
                self._db.execute(
                    "UPDATE jobs SET effects_review_required=1,revision=revision+1,updated_at=?,"
                    "reason_code=CASE WHEN state='needs_review' THEN reason_code ELSE 'failed_turn_effects_unreviewed' END,"
                    "state='needs_review' WHERE job_id=? AND effects_review_required=0",
                    (self._now(), holder),
                )
            if failed["job_id"] not in holders:
                # Review follows the actual event owner. Retire only the old
                # empty fence, so a later explicit manual recovery survives a
                # second restart; all historical proofs/effects stay intact.
                self._db.execute(
                    "UPDATE jobs SET state='retired',reason_code='failed_request_review_transferred' "
                    "WHERE job_id=? AND state='failed_waiting_input'",
                    (failed["job_id"],),
                )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        db = getattr(self, "_db", None)
        if db is not None:
            db.close()
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def __enter__(self) -> TelegramInbox:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _now(self) -> str:
        return _timestamp(self._clock())

    def _meta(self, key: str) -> str:
        row = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if row is None:
            raise InboxError("inbox_metadata_unavailable")
        return str(row[0])

    @property
    def generation(self) -> int:
        return int(self._meta("generation"))

    @contextmanager
    def _write(
        self,
        *,
        changed_only: bool = False,
        startup: bool = False,
        verify_only: bool = False,
        execution_job: sqlite3.Row | None = None,
    ) -> Iterator[None]:
        if self._startup_writing:
            yield
            return
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                # The single writer already checked the job. Time can still advance
                # while SQLite waits for the lock. Delivery readback is independent.
                if execution_job is not None:
                    self._require_execution_deadline(execution_job)
                before = self._db.total_changes
                self._startup_writing = startup
                try:
                    yield
                finally:
                    self._startup_writing = False
                if not verify_only and (not changed_only or self._db.total_changes != before):
                    self._db.execute("UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='generation'")
                if startup:
                    self._secure_files()
                if verify_only:
                    self._db.rollback()
            if not startup:
                self._secure_files()
        except sqlite3.Error:
            raise InboxError("inbox_storage_failed") from None

    @contextmanager
    def work_startup(self, *, verify_only: bool) -> Iterator[None]:
        with self._write(changed_only=True, startup=True, verify_only=verify_only):
            yield

    def receipt_store_id(self) -> str | None:
        row = self._db.execute("SELECT value FROM metadata WHERE key='transport_receipts_v1'").fetchone()
        if row is None:
            return None
        if not re.fullmatch(r"[a-f0-9]{32}", row[0]):
            raise InboxError("inbox_receipt_store_invalid")
        self._db.execute("SELECT receipt_key,entry,peer_id,message_id FROM transport_receipts LIMIT 0")
        return str(row[0])

    def transport_receipts(
        self, *, key: str | None = None, message_id: int | None = None, peer_id: int | None = None
    ) -> dict[str, dict[str, Any]]:
        query = "SELECT receipt_key,entry,peer_id,message_id FROM transport_receipts"
        args: tuple[Any, ...] = ()
        if peer_id is not None:
            query += " WHERE peer_id=? OR peer_id IS NULL"
            args = (peer_id,)
        elif key is not None:
            query += " WHERE receipt_key=?"
            args = (key,)
            if message_id is not None:
                query += " OR message_id=?"
                args += (message_id,)
        return checked_transport_rows(self._db.execute(query, args))

    def save_transport_receipt(self, key: str, entry: dict[str, Any]) -> None:
        with self._write():
            self._db.execute(
                "INSERT INTO transport_receipts(receipt_key,entry,peer_id,message_id) VALUES (?,?,?,?) "
                "ON CONFLICT(receipt_key) DO UPDATE SET entry=excluded.entry,"
                "peer_id=excluded.peer_id,message_id=excluded.message_id",
                (
                    key,
                    json.dumps(entry, separators=(",", ":"), allow_nan=False),
                    entry.get("peer_id"),
                    entry.get("message_id"),
                ),
            )

    def import_transport_receipts(self, entries: dict[str, dict[str, Any]]) -> str:
        """Offline migration. No foreign key to jobs, whose retention is shorter."""
        store_id = secrets.token_hex(16)
        with self.work_startup(verify_only=False):
            self._db.execute(
                "CREATE TABLE transport_receipts(receipt_key TEXT PRIMARY KEY, entry TEXT NOT NULL, "
                "peer_id INTEGER, message_id INTEGER)"
            )
            self._db.execute("CREATE INDEX transport_by_peer ON transport_receipts(peer_id)")
            self._db.execute("CREATE INDEX transport_by_message ON transport_receipts(message_id)")
            for key, entry in entries.items():
                self.save_transport_receipt(key, entry)
            if self.transport_receipts() != entries:
                raise InboxError("inbox_receipt_import_mismatch")
            self._db.execute("INSERT INTO metadata VALUES ('transport_receipts_v1',?)", (store_id,))
        return store_id

    def retire_transport_receipts(self, exported: dict[str, dict[str, Any]]) -> None:
        with self._write():
            if self.transport_receipts() != exported:
                raise InboxError("inbox_receipt_export_mismatch")
            self._db.execute("DROP TABLE transport_receipts")
            self._db.execute("DELETE FROM metadata WHERE key='transport_receipts_v1'")

    def work_release_activation_target(self) -> str | None:
        row = self._db.execute("SELECT value FROM metadata WHERE key='work_release_activation_target'").fetchone()
        return str(row[0]) if row is not None else None

    def record_work_release_activation(self, release: str) -> None:
        with self._write():
            self._db.execute(
                "INSERT INTO metadata VALUES ('work_release_activation_target', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (release,),
            )

    @staticmethod
    def _event_sequence(event_id: Any) -> str:
        if not isinstance(event_id, str) or EVENT_PATTERN.fullmatch(event_id) is None:
            raise InboxError("inbound_event_invalid")
        return event_id.removeprefix("inbound-")

    def _event_row(self, event_id: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM events WHERE sequence=?", (self._event_sequence(event_id),)).fetchone()
        if row is None:
            raise InboxError("inbound_event_unavailable")
        return row

    def resolve(self, event_id: str) -> InboundReference:
        row = self._event_row(event_id)
        if self._db.execute("SELECT 1 FROM nonclient_sources WHERE sequence=?", (row["sequence"],)).fetchone():
            raise InboxError("inbound_event_not_client")
        return InboundReference(int(row["sequence"]), row["peer_id"], row["message_id"], row["received_at"])

    def resolve_identity_pending(self, event_id: str) -> InboundReference:
        """Return the locator for trusted identity reconciliation, never its content."""
        row = self._event_row(event_id)
        source = self._db.execute(
            "SELECT source_kind FROM nonclient_sources WHERE sequence=?", (row["sequence"],)
        ).fetchone()
        if row["state"] != "identity_pending" or source is None or source[0] != "unknown":
            raise InboxError("inbound_identity_not_pending")
        return InboundReference(int(row["sequence"]), row["peer_id"], row["message_id"], row["received_at"])

    def resolve_bot_notification(self, event_id: str) -> InboundReference:
        """Return only a pending bot locator for a trusted notification reader."""
        row = self._event_row(event_id)
        source = self._db.execute(
            "SELECT source_kind FROM nonclient_sources WHERE sequence=?", (row["sequence"],)
        ).fetchone()
        if row["state"] != "bot_pending" or source is None or source[0] != "bot":
            raise InboxError("inbound_event_not_bot_pending")
        return InboundReference(int(row["sequence"]), row["peer_id"], row["message_id"], row["received_at"])

    def event_state(self, event_id: str) -> str:
        return str(self._event_row(event_id)["state"])

    def require_open(self, event_id: str) -> InboundReference:
        event = self.resolve(event_id)
        if self.event_state(event_id) != "open":
            raise InboxError("inbound_event_not_open")
        return event

    def bind_work_account(self, peer_id: int) -> None:
        """Bind the durable inbox to the authenticated work account."""
        value = str(_positive(peer_id, "inbox_work_account_invalid"))
        row = self._db.execute("SELECT value FROM metadata WHERE key='work_account_peer_id'").fetchone()
        if row is not None:
            if row[0] != value:
                raise InboxError("inbox_work_account_changed")
            return
        with self._write():
            self._db.execute("INSERT INTO metadata VALUES ('work_account_peer_id', ?)", (value,))

    def configure_owner_route(self, peer_id: int | None) -> None:
        """Startup cutover: old client test refs never acquire owner authority."""
        if peer_id is None:
            return
        _positive(peer_id, "inbound_peer_invalid")
        if self._db.execute("SELECT 1 FROM owner_role_epochs WHERE peer_id=?", (peer_id,)).fetchone():
            return
        if self._instruction_pair is None:
            raise InboxError("inbox_instruction_invalid")
        with self._write():
            self._db.execute("INSERT INTO owner_role_epochs VALUES (?,?)", (peer_id, self._now()))
            sequences = [
                row[0]
                for row in self._db.execute(
                    "SELECT sequence FROM events WHERE peer_id=? AND state='open' AND job_id IS NULL", (peer_id,)
                )
            ]
            if sequences:
                self._hold_refs(
                    sequences, peer_id, *self._instruction_pair, reason_code="owner_role_transition_review_required"
                )
                self._db.executemany("DELETE FROM boundary_holds WHERE sequence=?", [(item,) for item in sequences])

    def owner_pending(self, peer_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
        """Exact unclaimed owner locators, independent of the client execution slot."""
        _positive(peer_id, "inbound_peer_invalid")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InboxError("inbox_page_limit_invalid")
        if self._db.execute("SELECT 1 FROM metadata WHERE key='work_client_only'").fetchone():
            return []
        return [
            {"event_id": f"inbound-{row['sequence']}", "received_at": row["received_at"]}
            for row in self._db.execute(
                "SELECT events.sequence,events.received_at FROM events JOIN owner_role_epochs USING(peer_id) "
                "WHERE peer_id=? AND state='open' AND job_id IS NULL AND received_at>=started_at "
                "AND NOT EXISTS (SELECT 1 FROM boundary_holds WHERE boundary_holds.sequence=events.sequence) "
                "ORDER BY received_at,events.rowid LIMIT ?",
                (peer_id, limit),
            )
        ]

    def configure_client_only(self, previous_owner_peer_id: int | None) -> None:
        """Cut over once; do not replay old management messages as new clients."""
        if self._db.execute("SELECT 1 FROM metadata WHERE key='work_client_only'").fetchone():
            return
        with self._write():
            if previous_owner_peer_id is not None and self._instruction_pair is not None:
                sequences = [
                    row[0]
                    for row in self._db.execute(
                        "SELECT sequence FROM events WHERE peer_id=? AND state='open' AND job_id IS NULL",
                        (previous_owner_peer_id,),
                    )
                ]
                if sequences:
                    self._hold_refs(
                        sequences, previous_owner_peer_id, *self._instruction_pair, reason_code="retired_owner_route"
                    )
                # Old management locators must neither replay as clients nor
                # permanently hold future genuine client messages. Archive only
                # proven unstarted, effect-free routing-boundary records.
                self._db.execute(
                    "UPDATE jobs SET state='retired',revision=revision+1,updated_at=? WHERE peer_id=? "
                    "AND reason_code IN ('retired_owner_route','owner_role_transition_review_required') "
                    "AND execution_proof='not_started' AND NOT EXISTS "
                    "(SELECT 1 FROM effects WHERE effects.job_id=jobs.job_id AND (attempted=1 OR verified=1)) "
                    "AND NOT EXISTS (SELECT 1 FROM global_slot WHERE global_slot.job_id=jobs.job_id)",
                    (self._now(), previous_owner_peer_id),
                )
                self._db.execute(
                    "UPDATE events SET state='retired',completed_at=? WHERE job_id IN "
                    "(SELECT job_id FROM jobs WHERE peer_id=? AND state='retired')",
                    (self._now(), previous_owner_peer_id),
                )
            self._db.execute("INSERT INTO metadata VALUES ('work_client_only','1')")

    def require_owner_source(self, event_id: str, owner_peer_id: int) -> InboundReference:
        event = self._event_row(event_id)
        if event["peer_id"] != owner_peer_id:
            raise InboxError("inbox_owner_target_mismatch")
        epoch = self._db.execute(
            "SELECT started_at FROM owner_role_epochs WHERE peer_id=?", (owner_peer_id,)
        ).fetchone()
        if event["state"] == "routed" and self.owner_route_receipt(event_id) is not None:
            return self.resolve(event_id)
        if self._db.execute("SELECT 1 FROM metadata WHERE key='work_client_only'").fetchone():
            raise InboxError("inbox_owner_route_retired")
        if (
            epoch is None
            or event["received_at"] < epoch[0]
            or event["state"] != "open"
            or event["job_id"] is not None
            or self._db.execute("SELECT 1 FROM boundary_holds WHERE sequence=?", (event["sequence"],)).fetchone()
        ):
            raise InboxError("inbox_owner_event_not_pending")
        return self.resolve(event_id)

    def owner_route_receipt(self, event_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT receipt_id,job_id,accepted_at FROM owner_routes WHERE sequence=?",
            (self._event_sequence(event_id),),
        ).fetchone()
        return None if row is None else {"event_id": event_id, **dict(row), "outcome": "routed", "role": "M1"}

    def owner_routes_unfinished(self, *, limit: int = 50) -> list[dict[str, str]]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InboxError("inbox_page_limit_invalid")
        return [
            {"event_id": f"inbound-{row['sequence']}", "receipt_id": row["receipt_id"]}
            for row in self._db.execute(
                "SELECT owner_routes.sequence,receipt_id FROM owner_routes JOIN events USING(sequence) "
                "WHERE events.completed_at IS NULL ORDER BY accepted_at,events.rowid LIMIT ?",
                (limit,),
            )
        ]

    def record(
        self,
        peer_id: int,
        message_id: int,
        received_at: str | None = None,
        *,
        timestamp_precision: str = "exact",
        source_kind: str = "client",
    ) -> str | None:
        """Commit a locator in a duty window; unknown identity stays out of client work."""

        _positive(peer_id, "inbound_peer_invalid")
        _positive(message_id, "inbound_message_invalid")
        if not isinstance(source_kind, str) or source_kind not in {"client", "bot", "unknown"}:
            raise InboxError("inbound_source_kind_invalid")
        timestamp = self._now() if received_at is None else _timestamp(received_at)
        old = self._db.execute(
            "SELECT events.*,nonclient_sources.source_kind,nonclient_sources.duty_ambiguous "
            "FROM events LEFT JOIN nonclient_sources USING(sequence) WHERE peer_id=? AND message_id=?",
            (peer_id, message_id),
        ).fetchone()
        if old is not None:
            if old["source_kind"] == "bot" and source_kind == "client":
                raise InboxError("inbound_source_kind_conflict")
            if old["source_kind"] is None and source_kind == "bot":
                if old["sender_kind_verified"]:
                    raise InboxError("inbound_source_kind_conflict")
                # Before schema 9 every sender was implicitly a client. Keep
                # original job/receipt history, including unresolved holds.
                with self._write():
                    self._db.execute("INSERT INTO nonclient_sources VALUES (?,'bot',0)", (old["sequence"],))
                    self._db.execute(
                        "UPDATE events SET sender_kind_verified=1,"
                        "state=CASE WHEN state='open' AND job_id IS NULL THEN 'bot_pending' ELSE state END "
                        "WHERE sequence=?",
                        (old["sequence"],),
                    )
                    self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
                return f"inbound-{old['sequence']}"
            if old["source_kind"] is None and source_kind == "client" and not old["sender_kind_verified"]:
                with self._write():
                    self._db.execute("UPDATE events SET sender_kind_verified=1 WHERE sequence=?", (old["sequence"],))
            if old["source_kind"] == "unknown" and source_kind != "unknown":
                with self._write():
                    if source_kind == "bot":
                        self._db.execute(
                            "UPDATE nonclient_sources SET source_kind='bot' WHERE sequence=?", (old["sequence"],)
                        )
                        self._db.execute("UPDATE events SET state='bot_pending' WHERE sequence=?", (old["sequence"],))
                    else:
                        self._db.execute("DELETE FROM nonclient_sources WHERE sequence=?", (old["sequence"],))
                        self._activate_client_event(
                            old["sequence"], peer_id, message_id, old["received_at"], bool(old["duty_ambiguous"])
                        )
            return f"inbound-{old['sequence']}"
        checkpoint = self.checkpoint(peer_id)
        if checkpoint is not None and message_id <= checkpoint:
            return None
        classification = self.duty_classification(timestamp, timestamp_precision=timestamp_precision)
        if classification == "excluded":
            return None
        rejected = False
        sequence = str(secrets.randbits(128) or 1)
        with self._write():
            self._prune()
            count = self._db.execute(
                "SELECT COUNT(*) FROM events WHERE state IN ('open','bot_pending','identity_pending')"
            ).fetchone()[0]
            if count >= self._max_open_events:
                self._db.execute("UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='rejected_events'")
                self._gap(peer_id, message_id, timestamp, "capacity")
                rejected = True
            else:
                self._db.execute("INSERT OR IGNORE INTO peers(peer_id) VALUES (?)", (peer_id,))
                if source_kind != "client":
                    # Any new message can make an active peer's history stale,
                    # even when the locator must not become client work.
                    self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
                context = self._peer_revision(peer_id)
                state = {"client": "open", "bot": "bot_pending", "unknown": "identity_pending"}[source_kind]
                self._db.execute(
                    "INSERT INTO events(sequence,peer_id,message_id,received_at,state,context_revision,content_revision) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (sequence, peer_id, message_id, timestamp, state, context, context),
                )
                if source_kind == "client":
                    self._activate_client_event(sequence, peer_id, message_id, timestamp, classification == "ambiguous")
                else:
                    self._db.execute(
                        "INSERT INTO nonclient_sources VALUES (?,?,?)",
                        (sequence, source_kind, int(classification == "ambiguous")),
                    )
        if rejected:
            raise InboxError("inbound_monitor_full")
        return f"inbound-{sequence}"

    def _activate_client_event(
        self, sequence: str, peer_id: int, message_id: int, timestamp: str, duty_ambiguous: bool
    ) -> None:
        # Caller holds the write transaction. Use the original locator and duty decision.
        self._db.execute(
            "UPDATE events SET job_id=NULL WHERE peer_id=? AND state='open' AND job_id IN "
            "(SELECT job_id FROM jobs WHERE peer_id=? AND state='failed_waiting_input' "
            "AND execution_proof='not_started')",
            (peer_id, peer_id),
        )
        self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
        context = self._peer_revision(peer_id)
        self._db.execute(
            "UPDATE events SET state='open',context_revision=?,content_revision=? WHERE sequence=?",
            (context, context, sequence),
        )
        owner_epoch = self._db.execute(
            "SELECT started_at FROM owner_role_epochs WHERE peer_id=?", (peer_id,)
        ).fetchone()
        if self._db.execute("SELECT 1 FROM metadata WHERE key='work_client_only'").fetchone():
            owner_epoch = None
        hold_reason = (
            "owner_role_transition_review_required"
            if owner_epoch and timestamp < owner_epoch[0]
            else "duty_boundary_ambiguous"
            if duty_ambiguous
            else None
        )
        if hold_reason:
            if self._instruction_pair is not None:
                self._hold_refs([sequence], peer_id, *self._instruction_pair, reason_code=hold_reason)
            else:
                self._db.execute("INSERT INTO boundary_holds VALUES (?,?)", (sequence, hold_reason))
                self._gap(peer_id, message_id, timestamp, "boundary_instruction_unavailable")

    def acknowledge_bot_notification(self, event_id: str) -> None:
        """Complete only a known bot notification; retries are harmless."""
        row = self._event_row(event_id)
        source = self._db.execute(
            "SELECT source_kind FROM nonclient_sources WHERE sequence=?", (row["sequence"],)
        ).fetchone()
        if source is None or source[0] != "bot":
            raise InboxError("inbound_event_not_bot")
        if row["state"] == "no_reply_needed":
            return
        if row["state"] != "bot_pending":
            raise InboxError("inbound_event_not_bot_pending")
        with self._write():
            self._db.execute(
                "UPDATE events SET state='no_reply_needed',completed_at=? WHERE sequence=? AND state='bot_pending'",
                (self._now(), row["sequence"]),
            )

    def import_event(
        self,
        event_id: str,
        peer_id: int,
        message_id: int,
        received_at: str,
        *,
        state: str = "open",
        instruction_root: str,
        instruction_revision: str,
    ) -> str:
        self.import_references(
            [
                {
                    "event_id": event_id,
                    "peer_id": peer_id,
                    "message_id": message_id,
                    "received_at": received_at,
                    "state": state,
                }
            ],
            instruction_root=instruction_root,
            instruction_revision=instruction_revision,
        )
        return event_id

    def import_references(
        self, references: list[dict[str, Any]], *, instruction_root: str, instruction_revision: str
    ) -> dict[str, Any]:
        """Atomically import exact legacy locators, held for explicit reconciliation.

        A legacy ``reply_verified`` can mean only an initial acknowledgement, so
        every imported locator requires review rather than automatically replaying
        or treating the old technical closure as a final business result.
        """

        self._instruction(instruction_root, instruction_revision)
        if not isinstance(references, list) or len(references) > self._max_open_events:
            raise InboxError("inbox_import_invalid")
        prepared: list[tuple[str, int, int, str]] = []
        seen_ids: set[str] = set()
        seen_refs: set[tuple[int, int]] = set()
        fields = {"event_id", "peer_id", "message_id", "received_at", "state"}
        for reference in references:
            if not isinstance(reference, dict) or set(reference) != fields:
                raise InboxError("inbox_import_invalid")
            sequence = self._event_sequence(reference["event_id"])
            peer = _positive(reference["peer_id"], "inbound_peer_invalid")
            message = _positive(reference["message_id"], "inbound_message_invalid")
            at = _timestamp(reference["received_at"])
            state = reference["state"]
            if not isinstance(state, str) or state not in {"open", "reply_verified", "no_reply_needed"}:
                raise InboxError("inbound_state_invalid")
            if sequence in seen_ids or (peer, message) in seen_refs:
                raise InboxError("inbound_import_conflict")
            seen_ids.add(sequence)
            seen_refs.add((peer, message))
            old = self._db.execute(
                "SELECT sequence,peer_id,message_id FROM events WHERE sequence=? OR (peer_id=? AND message_id=?)",
                (sequence, peer, message),
            ).fetchone()
            if old is not None:
                if (old["sequence"], old["peer_id"], old["message_id"]) != (sequence, peer, message):
                    raise InboxError("inbound_import_conflict")
            else:
                prepared.append((sequence, peer, message, at))
        unfinished = self._db.execute(
            "SELECT COUNT(*) FROM events WHERE state IN ('open','bot_pending','identity_pending')"
        ).fetchone()[0]
        if unfinished + len(prepared) > self._max_open_events:
            raise InboxError("inbound_monitor_full")
        if not prepared:
            return {
                "imported": 0,
                "event_ids": [f"inbound-{sequence}" for sequence in sorted(seen_ids)],
                "review_job_ids": [],
            }
        jobs: list[str] = []
        with self._write():
            for sequence, peer, message, at in prepared:
                self._db.execute("INSERT OR IGNORE INTO peers(peer_id) VALUES (?)", (peer,))
                self._db.execute(
                    "UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?",
                    (peer,),
                )
                self._db.execute(
                    "INSERT INTO events(sequence,peer_id,message_id,received_at,state,context_revision,content_revision) "
                    "VALUES (?,?,?,?,'open',?,?)",
                    (sequence, peer, message, at, self._peer_revision(peer), self._peer_revision(peer)),
                )
            remaining = sorted(prepared, key=lambda item: (item[3], item[0]))
            while remaining:
                first = remaining[0]
                upper = _timestamp(datetime.fromisoformat(first[3]) + timedelta(seconds=300))
                group = [item for item in remaining if item[1] == first[1] and item[3] <= upper][:5]
                remaining = [item for item in remaining if item not in group]
                job_id = "job-" + secrets.token_hex(16)
                jobs.append(job_id)
                now = self._now()
                self._db.execute(
                    "INSERT INTO jobs(job_id,peer_id,state,revision,lease,context_revision,instruction_root,"
                    "instruction_revision,created_at,updated_at,reason_code) "
                    "VALUES (?,?,'needs_review',1,?,?,?,?,?,?,'legacy_import_review_required')",
                    (
                        job_id,
                        first[1],
                        secrets.token_urlsafe(32),
                        self._peer_revision(first[1]),
                        instruction_root,
                        instruction_revision,
                        now,
                        now,
                    ),
                )
                self._db.executemany(
                    "UPDATE events SET job_id=? WHERE sequence=?", [(job_id, item[0]) for item in group]
                )
        return {
            "imported": len(prepared),
            "event_ids": [f"inbound-{item[0]}" for item in prepared],
            "review_job_ids": jobs,
        }

    def events(self, *, limit: int = 100, after_event_id: str | None = None) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 256:
            raise InboxError("inbox_page_limit_invalid")
        cursor = 0
        if after_event_id is not None:
            row = self._db.execute(
                "SELECT rowid FROM events WHERE sequence=?", (self._event_sequence(after_event_id),)
            ).fetchone()
            if row is None:
                raise InboxError("inbound_event_unavailable")
            cursor = row[0]
        return [
            {"event_id": f"inbound-{row['sequence']}", "received_at": row["received_at"], "state": row["state"]}
            for row in self._db.execute(
                "SELECT sequence,received_at,state FROM events WHERE rowid>? ORDER BY rowid LIMIT ?", (cursor, limit)
            )
        ]

    def context(self, event_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 5:
            raise InboxError("inbound_context_limit_invalid")
        self.resolve(event_id)
        anchor = self._event_row(event_id)
        lower = _timestamp(datetime.fromisoformat(anchor["received_at"]) - timedelta(seconds=300))
        upper = _timestamp(datetime.fromisoformat(anchor["received_at"]) + timedelta(seconds=300))
        rows = self._db.execute(
            "SELECT sequence,received_at,state FROM ("
            "SELECT rowid AS insertion_order,sequence,received_at,state FROM events "
            "WHERE peer_id=? AND received_at BETWEEN ? AND ? "
            "AND NOT EXISTS (SELECT 1 FROM nonclient_sources WHERE nonclient_sources.sequence=events.sequence) "
            "ORDER BY CASE WHEN sequence=? THEN 0 ELSE 1 END,"
            "ABS(julianday(received_at)-julianday(?)),rowid LIMIT ?) "
            "ORDER BY received_at,insertion_order",
            (anchor["peer_id"], lower, upper, anchor["sequence"], anchor["received_at"], limit),
        )
        return [{"event_id": f"inbound-{row[0]}", "received_at": row[1], "state": row[2]} for row in rows]

    def _peer_revision(self, peer_id: int) -> int:
        row = self._db.execute("SELECT context_revision FROM peers WHERE peer_id=?", (peer_id,)).fetchone()
        if row is None:
            raise InboxError("inbox_peer_unavailable")
        return int(row[0])

    def _event_coverage_sha256(self, event_ids: list[str]) -> str:
        versions = [f"{event_id}\0{self._event_row(event_id)['content_revision']}\n" for event_id in sorted(event_ids)]
        return hashlib.sha256("".join(versions).encode("ascii")).hexdigest()

    def _effect_covers_current_content(self, effect: dict[str, Any], job: dict[str, Any]) -> bool:
        return effect["event_coverage_sha256"] == self._event_coverage_sha256(job["event_ids"])

    def _invalidate_peer_content(self, peer_id: int, message_ids: list[int] | None = None) -> None:
        # New, unattached input does not change earlier event coverage. Exact
        # edit/deletion callbacks invalidate only the matching incoming locators.
        self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
        query = "UPDATE events SET content_revision=? WHERE peer_id=? AND state='open'"
        params: list[Any] = [self._peer_revision(peer_id), peer_id]
        if message_ids is not None:
            query += " AND message_id IN (" + ",".join("?" for _ in message_ids) + ")"
            params.extend(message_ids)
        self._db.execute(query, params)

    def open_message_locators(self, message_ids: list[int], peer_id: int | None = None) -> list[dict[str, int]]:
        """Match a deletion callback to exact durable private locators, without content."""
        if peer_id is not None:
            _positive(peer_id, "inbound_peer_invalid")
        for message_id in message_ids:
            _positive(message_id, "inbound_message_invalid")
        identifiers = sorted(set(message_ids))
        found: list[dict[str, int]] = []
        for offset in range(0, len(identifiers), 200):
            chunk = identifiers[offset : offset + 200]
            query = "SELECT peer_id,message_id FROM events WHERE state='open' AND message_id IN ("
            query += ",".join("?" for _ in chunk) + ")"
            params = chunk + ([peer_id] if peer_id is not None else [])
            if peer_id is not None:
                query += " AND peer_id=?"
            found.extend(dict(row) for row in self._db.execute(query, params))
        return found

    def invalidate_context(self, peer_id: int, *, message_ids: list[int] | None = None) -> None:
        """Invalidate drafts after a bridge-observed edit/deletion; retain no content."""
        _positive(peer_id, "inbound_peer_invalid")
        if message_ids is not None:
            if not isinstance(message_ids, list) or not message_ids:
                raise InboxError("inbound_message_invalid")
            for message_id in message_ids:
                _positive(message_id, "inbound_message_invalid")
        if self._db.execute("SELECT 1 FROM peers WHERE peer_id=?", (peer_id,)).fetchone() is None:
            return
        with self._write():
            self._invalidate_peer_content(peer_id, message_ids)

    def require_current_context(self, job_id: str) -> None:
        job = self._job_row(job_id)
        if job["context_revision"] != self._peer_revision(job["peer_id"]):
            raise InboxError("inbox_context_stale")

    def status(self) -> dict[str, Any]:
        counts = dict(self._db.execute("SELECT state,COUNT(*) FROM events GROUP BY state"))
        oldest = self._db.execute("SELECT MIN(received_at) FROM events WHERE state='open'").fetchone()[0]
        age = (
            0
            if oldest is None
            else max(0, int((datetime.fromisoformat(self._now()) - datetime.fromisoformat(oldest)).total_seconds()))
        )
        return {
            "enabled": self._meta("duty_enabled") == "1",
            "execution_paused": self._meta("execution_paused") == "1",
            "execution_revision": int(self._meta("execution_revision")),
            "generation": self.generation,
            "retention": "protected_sqlite",
            "pending_events": counts.get("open", 0),
            "open_events": counts.get("open", 0),
            "bot_pending_events": counts.get("bot_pending", 0),
            "identity_pending_events": counts.get("identity_pending", 0),
            "unfinished_events": counts.get("open", 0)
            + counts.get("bot_pending", 0)
            + counts.get("identity_pending", 0),
            "retained_events": sum(counts.values()),
            "reply_verified_events": counts.get("reply_verified", 0),
            "routed_events": counts.get("routed", 0),
            "no_reply_needed_events": counts.get("no_reply_needed", 0),
            "dropped_events": 0,
            "dropped_open_events": 0,
            "rejected_events": int(self._meta("rejected_events")),
            "oldest_pending_age_seconds": age,
            "gap_count": self._db.execute("SELECT COUNT(*) FROM gaps").fetchone()[0],
            **self.job_status(),
        }

    def job_status(self) -> dict[str, Any]:
        counts = dict(self._db.execute("SELECT state,COUNT(*) FROM jobs GROUP BY state"))
        slots = list(
            self._db.execute(
                "SELECT jobs.job_id,jobs.deadline_at,jobs.state,global_slot.phase AS slot_phase "
                "FROM global_slot JOIN jobs USING(job_id) ORDER BY jobs.created_at,jobs.job_id"
            )
        )
        return {
            "active_jobs": sum(counts.get(state, 0) for state in ACTIVE_STATES)
            + sum(slot["state"] == "waiting_control" for slot in slots),
            "waiting_control_jobs": counts.get("waiting_control", 0),
            "needs_review_jobs": counts.get("needs_review", 0),
            "completed_jobs": counts.get("completed", 0),
            "needs_review_events": self._db.execute(
                "SELECT COUNT(*) FROM events LEFT JOIN jobs USING(job_id) "
                "WHERE events.state='open' AND (jobs.state='needs_review' OR EXISTS "
                "(SELECT 1 FROM boundary_holds WHERE boundary_holds.sequence=events.sequence))"
            ).fetchone()[0],
            "schema_version": INBOX_SCHEMA_VERSION,
            "worker_protocol": WORKER_PROTOCOL_VERSION,
            "context_mode": "parallel_peer_v1",
            "active_slots": [{key: slot[key] for key in ("job_id", "deadline_at", "slot_phase")} for slot in slots],
            "global_slot": (
                {key: slots[0][key] for key in ("job_id", "deadline_at", "slot_phase")} if len(slots) == 1 else None
            ),
            "compatibility_hold": self._compatibility_hold(),
            "held_peers": self._db.execute(
                # Persistent peer bindings outlive terminal job history. Count
                # only actual holds, deduplicating overlaps and repeated jobs.
                "SELECT COUNT(*) FROM (SELECT peer_id FROM jobs WHERE state='needs_review' "
                "UNION SELECT peer_id FROM peer_threads WHERE state<>'ready')"
            ).fetchone()[0],
        }

    def _compatibility_hold(self) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM jobs WHERE context_mode='legacy' AND execution_proof IS NULL "
                "AND state IN ('claimed','start_intent','running','needs_review') LIMIT 1"
            ).fetchone()
            is not None
        )

    def execution_slot_refs(self) -> list[dict[str, Any]]:
        """Read active identities without collecting each peer's effects and history."""
        slots = []
        for row in self._db.execute(
            "SELECT s.job_id, j.peer_id, s.phase AS slot_phase "
            "FROM global_slot s LEFT JOIN jobs j USING(job_id) ORDER BY s.rowid"
        ):
            if row["peer_id"] is None:
                raise InboxError("inbox_job_unavailable")
            slots.append(dict(row))
        return slots

    def execution_slots(self) -> list[dict[str, Any]]:
        return [self.read_job(slot["job_id"]) | slot for slot in self.execution_slot_refs()]

    def execution_slot(self, *, job_id: str | None = None, peer_id: int | None = None) -> dict[str, Any] | None:
        if job_id is not None:
            self._job_row(job_id)
        if peer_id is not None:
            _positive(peer_id, "inbound_peer_invalid")
        slots = [
            slot
            for slot in self.execution_slot_refs()
            if (job_id is None or slot["job_id"] == job_id) and (peer_id is None or slot["peer_id"] == peer_id)
        ]
        if len(slots) > 1:
            raise InboxError("inbox_execution_ambiguous")
        return self.read_job(slots[0]["job_id"]) | slots[0] if slots else None

    def progress(self, *, job_id: str, lease: str) -> dict[str, Any]:
        """Extend an unexpired lease only when the executor observes progress."""
        _token(lease, "inbox_lease_invalid")
        with self._write():
            job = self._job_row(job_id)
            if not hmac.compare_digest(job["lease"], lease):
                raise InboxError("inbox_lease_mismatch")
            if job["state"] not in {"running", "completed", "waiting_control"} or job["manual_recovery"]:
                raise InboxError("inbox_effect_state_invalid")
            now = self._require_execution(job)
            deadline = _timestamp(now + timedelta(seconds=REQUEST_DEADLINE_SECONDS))
            self._db.execute("UPDATE jobs SET deadline_at=MAX(deadline_at,?) WHERE job_id=?", (deadline, job_id))
        return self.read_job(job_id)

    def configure_instructions(self, instruction_root: str, instruction_revision: str) -> None:
        """Set the bridge's validated physical capture snapshot for new holds."""

        self._instruction(instruction_root, instruction_revision)
        self._instruction_pair = (instruction_root, instruction_revision)

    @property
    def configured_instructions(self) -> tuple[str, str] | None:
        return self._instruction_pair

    def _hold_refs(
        self, sequences: list[str], peer_id: int, instruction_root: str, instruction_revision: str, *, reason_code: str
    ) -> None:
        job_id = "job-" + secrets.token_hex(16)
        now = self._now()
        self._db.execute(
            "INSERT INTO jobs(job_id,peer_id,state,revision,lease,context_revision,instruction_root,"
            "instruction_revision,created_at,updated_at,reason_code,context_mode,execution_proof,proof_at) "
            "VALUES (?,?,'needs_review',1,?,?,?,?,?,?,?,'peer_v1','not_started',?)",
            (
                job_id,
                peer_id,
                secrets.token_urlsafe(32),
                self._peer_revision(peer_id),
                instruction_root,
                instruction_revision,
                now,
                now,
                reason_code,
                now,
            ),
        )
        self._db.executemany(
            "UPDATE events SET job_id=? WHERE sequence=?", [(job_id, sequence) for sequence in sequences]
        )

    def _promote_boundary_holds(self, instruction_root: str, instruction_revision: str) -> None:
        rows = list(
            self._db.execute(
                "SELECT events.sequence,events.peer_id,boundary_holds.reason_code FROM events JOIN boundary_holds USING(sequence) "
                "WHERE events.state='open' AND events.job_id IS NULL ORDER BY events.received_at,events.rowid"
            )
        )
        if not rows:
            return
        with self._write():
            for row in rows:
                self._hold_refs(
                    [row["sequence"]],
                    row["peer_id"],
                    instruction_root,
                    instruction_revision,
                    reason_code=row["reason_code"],
                )
                self._db.execute("DELETE FROM boundary_holds WHERE sequence=?", (row["sequence"],))

    @staticmethod
    def _instruction(instruction_root: str, instruction_revision: str) -> None:
        if (
            not isinstance(instruction_root, str)
            or len(instruction_root) > 4096
            or "\x00" in instruction_root
            or "\n" in instruction_root
            or not Path(instruction_root).is_absolute()
            or ".." in Path(instruction_root).parts
            or not isinstance(instruction_revision, str)
            or REVISION_PATTERN.fullmatch(instruction_revision) is None
        ):
            raise InboxError("inbox_instruction_invalid")

    def claim(
        self,
        *,
        instruction_root: str,
        instruction_revision: str,
        exclude_peer_id: int | None = None,
    ) -> dict[str, Any] | None:
        self._instruction(instruction_root, instruction_revision)
        if exclude_peer_id is not None:
            _positive(exclude_peer_id, "inbound_peer_invalid")
        if self._meta("duty_enabled") != "1" or self._meta("execution_paused") == "1":
            return None
        self._promote_boundary_holds(instruction_root, instruction_revision)
        if self._compatibility_hold():
            return None
        with self._write(changed_only=True):
            first = self._db.execute(
                "SELECT events.* FROM events WHERE state='open' AND job_id IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM nonclient_sources WHERE nonclient_sources.sequence=events.sequence) "
                "AND (? IS NULL OR events.peer_id<>?) "
                "AND NOT EXISTS (SELECT 1 FROM client_controls WHERE client_controls.peer_id=events.peer_id "
                "AND state<>'active') "
                "AND NOT EXISTS (SELECT 1 FROM global_slot WHERE global_slot.peer_id=events.peer_id) "
                "AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.peer_id=events.peer_id "
                "AND jobs.state IN ('claimed','start_intent','running','needs_review')) "
                "AND NOT EXISTS (SELECT 1 FROM peer_threads WHERE peer_threads.peer_id=events.peer_id "
                "AND peer_threads.state<>'ready') ORDER BY received_at,events.rowid LIMIT 1",
                (exclude_peer_id, exclude_peer_id),
            ).fetchone()
            if first is None:
                return None
            upper = _timestamp(datetime.fromisoformat(first["received_at"]) + timedelta(seconds=300))
            rows = list(
                self._db.execute(
                    "SELECT sequence FROM events WHERE state='open' AND job_id IS NULL AND peer_id=? "
                    "AND NOT EXISTS (SELECT 1 FROM nonclient_sources WHERE nonclient_sources.sequence=events.sequence) "
                    "AND received_at BETWEEN ? AND ? ORDER BY received_at,rowid LIMIT ?",
                    (first["peer_id"], first["received_at"], upper, 5),
                )
            )
            job_id = "job-" + secrets.token_hex(16)
            lease = secrets.token_urlsafe(32)
            now = self._now()
            deadline = _timestamp(datetime.fromisoformat(now) + timedelta(seconds=REQUEST_DEADLINE_SECONDS))
            self._db.execute(
                "INSERT INTO jobs(job_id,peer_id,state,revision,lease,context_revision,instruction_root,"
                "instruction_revision,created_at,updated_at,deadline_at,execution_revision,context_mode) "
                "VALUES (?,?,'claimed',1,?,?,?,?,?,?,?,?, 'peer_v1')",
                (
                    job_id,
                    first["peer_id"],
                    lease,
                    self._peer_revision(first["peer_id"]),
                    instruction_root,
                    instruction_revision,
                    now,
                    now,
                    deadline,
                    int(self._meta("execution_revision")),
                ),
            )
            self._db.execute("INSERT INTO global_slot VALUES (?,?,?,'claimed')", (job_id, first["peer_id"], lease))
            self._db.executemany("UPDATE events SET job_id=? WHERE sequence=?", [(job_id, row[0]) for row in rows])
        return self.read_job(job_id)

    def _job_row(self, job_id: Any) -> sqlite3.Row:
        if not isinstance(job_id, str) or JOB_PATTERN.fullmatch(job_id) is None:
            raise InboxError("inbox_job_invalid")
        row = self._db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise InboxError("inbox_job_unavailable")
        return row

    def has_execution_lease(self, job_id: str, lease: str) -> bool:
        """A completed result is readable only until Wake retires this execution."""
        return (
            self._db.execute("SELECT 1 FROM global_slot WHERE job_id=? AND lease=?", (job_id, lease)).fetchone()
            is not None
        )

    def read_job(self, job_id: str) -> dict[str, Any]:
        result = dict(self._job_row(job_id))
        result["event_ids"] = self._job_event_ids(job_id)
        result["effects"] = [
            dict(row)
            for row in self._db.execute("SELECT * FROM effects WHERE job_id=? ORDER BY created_at,rowid", (job_id,))
        ]
        result["outgoing_context"] = self.outgoing_context(result["peer_id"])
        result["client_control"] = self.client_control(result["peer_id"])
        result["prior_acknowledgements"] = [
            dict(row)
            for row in self._db.execute(
                "SELECT effect_key,job_id,receipt_key,sent_message_id,reply_to_message_id FROM effects "
                "WHERE peer_id=? AND kind='ack' AND verified=1 AND job_id<>? AND reply_to_message_id IN "
                "(SELECT message_id FROM events WHERE job_id=?) ORDER BY created_at",
                (result["peer_id"], job_id, job_id),
            )
        ]
        return result

    def outgoing_context(self, peer_id: int) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._db.execute(
                "SELECT message_id,origin FROM outgoing_observations WHERE peer_id=? ORDER BY message_id DESC LIMIT 100",
                (peer_id,),
            )
        ]

    def outgoing_origin(self, peer_id: int, message_id: int) -> str | None:
        row = self._db.execute(
            "SELECT origin FROM outgoing_observations WHERE peer_id=? AND message_id=?", (peer_id, message_id)
        ).fetchone()
        return str(row[0]) if row is not None else None

    def observe_outgoing(
        self,
        peer_id: int,
        message_id: int,
        *,
        native_origin: str | None = None,
        changes_context: bool = False,
        history_job_id: str | None = None,
        history_lease: str | None = None,
        history_revision: int | None = None,
    ) -> str:
        """Transport-authenticated self messages are context, never inbound work.

        An unresolved agent effect prevents attributing an unmatched message to
        a person. Exact verification later reconciles it without fake receipts.
        A verified direct send can change context while retaining agent origin.
        """
        _positive(peer_id, "inbound_peer_invalid")
        _positive(message_id, "inbound_message_invalid")
        job = None
        historical = False
        if any(value is not None for value in (history_job_id, history_lease, history_revision)):
            if (
                not isinstance(history_job_id, str)
                or not isinstance(history_lease, str)
                or type(history_revision) is not int
            ):
                raise InboxError("inbox_execution_slot_mismatch")
            job = self._lease(history_job_id, history_lease, history_revision)
            if job["state"] != "running" or job["peer_id"] != peer_id:
                raise InboxError("inbox_execution_slot_mismatch")
            self._require_execution(job)
            earliest = self._db.execute(
                "SELECT MIN(message_id) FROM events WHERE job_id=?", (history_job_id,)
            ).fetchone()[0]
            historical = earliest is not None and message_id < earliest
        existing = self._db.execute(
            "SELECT origin FROM outgoing_observations WHERE peer_id=? AND message_id=?", (peer_id, message_id)
        ).fetchone()
        if (
            native_origin not in {None, "agent", "unresolved"}
            or type(changes_context) is not bool
            or (changes_context and native_origin != "agent")
        ):
            raise InboxError("inbox_outgoing_origin_invalid")
        if existing is not None and existing[0] == "agent":
            return "agent"
        agent = self._db.execute(
            "SELECT 1 FROM effects WHERE peer_id=? AND sent_message_id=? AND verified=1 AND kind<>'handoff'",
            (peer_id, message_id),
        ).fetchone()
        unknown = self._db.execute(
            "SELECT 1 FROM effects WHERE peer_id=? AND attempted=1 AND verified=0 AND kind<>'handoff'", (peer_id,)
        ).fetchone()
        origin = (
            "agent"
            if agent or native_origin == "agent"
            else "unresolved"
            if unknown or native_origin == "unresolved"
            else "human"
        )
        if existing is not None:
            # A new pending send cannot change an already known human message.
            if existing[0] == origin or (existing[0] == "human" and origin != "agent"):
                return str(existing[0])
            with self._write(execution_job=job):
                self._db.execute(
                    "UPDATE outgoing_observations SET origin=? WHERE peer_id=? AND message_id=?",
                    (origin, peer_id, message_id),
                )
                if (origin == "human" or changes_context) and not historical:
                    self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
            return origin
        with self._write(execution_job=job):
            self._db.execute("INSERT OR IGNORE INTO peers(peer_id) VALUES (?)", (peer_id,))
            self._db.execute(
                "INSERT INTO outgoing_observations VALUES (?,?,?,?)", (peer_id, message_id, self._now(), origin)
            )
            if (origin == "human" or changes_context) and not historical:
                self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
        return origin

    def client_control(self, peer_id: int) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT state,revision,guidance_pending,guidance_count FROM client_controls WHERE peer_id=?", (peer_id,)
        ).fetchone()
        return dict(row) if row else {"state": "active", "revision": 0, "guidance_pending": 0, "guidance_count": 0}

    def require_client_send_allowed(self, peer_id: int, *, include_client_control: bool = True) -> None:
        if include_client_control:
            control = self.client_control(peer_id)
            if control["state"] != "active":
                raise InboxError("inbox_client_" + control["state"])
        if self._db.execute(
            "SELECT 1 FROM jobs WHERE peer_id=? AND effects_review_required=1 LIMIT 1", (peer_id,)
        ).fetchone():
            raise InboxError("inbox_resolution_review_required")
        if self._db.execute(
            "SELECT 1 FROM effects WHERE peer_id=? AND attempted=1 AND verified=0 LIMIT 1", (peer_id,)
        ).fetchone():
            raise InboxError("inbox_effect_outcome_unknown")

    def set_client_control(self, peer_id: int, *, action: str, expected_revision: int) -> dict[str, Any]:
        """Called only by the explicit trusted Codex control endpoint."""
        _positive(peer_id, "inbound_peer_invalid")
        if action not in {"check_variant", "context", "reconsider", "recover_guidance", "pause", "takeover", "resume"}:
            raise InboxError("inbox_client_control_invalid")
        if self._db.execute("SELECT 1 FROM peers WHERE peer_id=?", (peer_id,)).fetchone() is None:
            raise InboxError("inbox_client_unknown")
        old = self.client_control(peer_id)
        if type(expected_revision) is not int or old["revision"] != expected_revision:
            raise InboxError("inbox_revision_conflict")
        guidance = action in {"check_variant", "context", "reconsider", "recover_guidance"}
        if guidance and action != "recover_guidance" and old["guidance_count"] >= MAX_PENDING_GUIDANCE:
            raise InboxError("inbox_client_guidance_full")
        if action == "recover_guidance" and not old["guidance_pending"]:
            raise InboxError("inbox_guidance_recovery_unneeded")
        count = 1 if action == "recover_guidance" else old["guidance_count"] + int(guidance)
        state = {"pause": "paused", "takeover": "human_takeover", "resume": "active"}.get(action, old["state"])
        with self._write():
            self._db.execute(
                "INSERT INTO client_controls VALUES (?,?,?,?,?) ON CONFLICT(peer_id) DO UPDATE SET "
                "state=excluded.state,revision=excluded.revision,guidance_pending=excluded.guidance_pending,"
                "guidance_count=excluded.guidance_count",
                (peer_id, state, old["revision"] + 1, int(bool(count)), count),
            )
            self._db.execute("UPDATE peers SET context_revision=context_revision+1 WHERE peer_id=?", (peer_id,))
            if action == "resume":
                self._release_control_waiters(peer_id)
        return self.client_control(peer_id)

    def _release_control_waiters(self, peer_id: int) -> None:
        """Release only proven-stopped requests after explicit client resume.

        Called inside the current write transaction. Unknown effects and jobs
        whose model turn has not stopped retain their original binding.
        """
        if self.client_control(peer_id)["state"] != "active":
            return
        rows = list(
            self._db.execute(
                "SELECT job_id FROM jobs WHERE peer_id=? AND state='waiting_control' "
                "AND execution_proof IN ('completed','not_started')",
                (peer_id,),
            )
        )
        for row in rows:
            job_id = row["job_id"]
            if self._db.execute(
                "SELECT 1 FROM effects WHERE job_id=? AND attempted=1 AND (verified=0 OR kind<>'ack')",
                (job_id,),
            ).fetchone():
                continue
            self._transition(job_id, "released", reason_code="client_resumed")
            self._db.execute("UPDATE events SET job_id=NULL WHERE job_id=? AND state='open'", (job_id,))

    def _job_event_ids(self, job_id: str) -> list[str]:
        return [
            f"inbound-{row[0]}"
            for row in self._db.execute(
                "SELECT sequence FROM events WHERE job_id=? ORDER BY received_at,rowid", (job_id,)
            )
        ]

    def active_jobs(self) -> list[dict[str, Any]]:
        return [
            self.read_job(row[0])
            for row in self._db.execute(
                "SELECT job_id FROM jobs WHERE state IN ('claimed','start_intent','running','needs_review') "
                "OR (state='waiting_control' AND execution_proof IS NULL) "
                "ORDER BY created_at,rowid"
            )
        ]

    def active_job_page(self, *, limit: int = 50, after_job_id: str | None = None) -> dict[str, Any]:
        """Bounded IPC summaries in stable insertion order, excluding large payloads.

        A cursor still resolves after its job completes or releases. Full effects
        and the instruction path remain available through an exact ``read_job``.
        """

        if type(limit) is not int or not 1 <= limit <= 100:
            raise InboxError("inbox_page_limit_invalid")
        cursor = 0
        if after_job_id is not None:
            if not isinstance(after_job_id, str) or JOB_PATTERN.fullmatch(after_job_id) is None:
                raise InboxError("inbox_job_cursor_invalid")
            row = self._db.execute("SELECT rowid FROM jobs WHERE job_id=?", (after_job_id,)).fetchone()
            if row is None:
                raise InboxError("inbox_job_cursor_unavailable")
            cursor = row[0]
        rows = list(
            self._db.execute(
                "SELECT job_id,peer_id,state,revision,lease,context_revision,instruction_revision,"
                "thread_id,turn_id,reason_code,deadline_at,execution_revision,execution_proof,proof_at,"
                "context_mode,manual_recovery,effects_review_required FROM jobs "
                "WHERE rowid>? AND (state IN ('claimed','start_intent','running','needs_review') "
                "OR (state='waiting_control' AND execution_proof IS NULL)) "
                "ORDER BY rowid LIMIT ?",
                (cursor, limit + 1),
            )
        )
        has_more = len(rows) > limit
        jobs = [{**dict(row), "event_ids": self._job_event_ids(row["job_id"])} for row in rows[:limit]]
        return {"jobs": jobs, "next_job_id": jobs[-1]["job_id"] if has_more else None}

    def _lease(self, job_id: str, lease: str, expected_revision: int) -> sqlite3.Row:
        job = self._binding(job_id, lease, expected_revision)
        if job["state"] not in ACTIVE_STATES:
            raise InboxError("inbox_job_not_active")
        return job

    def _binding(self, job_id: str, lease: str, expected_revision: int) -> sqlite3.Row:
        _token(lease, "inbox_lease_invalid")
        _positive(expected_revision, "inbox_revision_invalid")
        job = self._job_row(job_id)
        if not hmac.compare_digest(job["lease"], lease):
            raise InboxError("inbox_lease_mismatch")
        if job["revision"] != expected_revision:
            raise InboxError("inbox_revision_conflict")
        return job

    def _require_execution(self, job: sqlite3.Row) -> datetime:
        slot = self._db.execute("SELECT * FROM global_slot WHERE job_id=?", (job["job_id"],)).fetchone()
        if slot is None or slot["job_id"] != job["job_id"] or not hmac.compare_digest(slot["lease"], job["lease"]):
            raise InboxError("inbox_execution_slot_mismatch")
        paused = self._meta("execution_paused") == "1"
        if job["manual_recovery"]:
            if not paused:
                raise InboxError("inbox_execution_stale")
        elif paused or self._meta("duty_enabled") != "1":
            raise InboxError("inbox_execution_paused")
        if job["execution_revision"] != int(self._meta("execution_revision")):
            raise InboxError("inbox_execution_stale")
        return self._require_execution_deadline(job)

    def _require_execution_deadline(self, job: sqlite3.Row) -> datetime:
        now = datetime.fromisoformat(self._now())
        if not job["manual_recovery"] and (
            job["deadline_at"] is None or datetime.fromisoformat(job["deadline_at"]) <= now
        ):
            raise InboxError("inbox_execution_deadline")
        return now

    def execution_authority(self, *, job_id: str, lease: str, expected_revision: int) -> dict[str, Any]:
        """A revocable write permit; delivery readback never requires this permit."""

        job = self._lease(job_id, lease, expected_revision)
        if job["effects_review_required"]:
            raise InboxError("inbox_resolution_review_required")
        if job["state"] != "running":
            raise InboxError("inbox_effect_state_invalid")
        self._require_execution(job)
        control = self.client_control(job["peer_id"])
        if control["state"] != "active":
            raise InboxError("inbox_client_" + control["state"])
        return {
            "job_id": job_id,
            "lease": lease,
            "revision": expected_revision,
            "execution_revision": job["execution_revision"],
            "deadline_at": job["deadline_at"],
            "thread_id": job["thread_id"],
            "turn_id": job["turn_id"],
            "manual_recovery": bool(job["manual_recovery"]),
            "peer_context_revision": self._peer_revision(job["peer_id"]),
            "client_control_revision": control["revision"],
            "duty_window_id": self._db.execute(
                "SELECT MAX(window_id) FROM duty_windows WHERE closed_at IS NULL"
            ).fetchone()[0],
        }

    def check_execution_authority(self, snapshot: dict[str, Any]) -> None:
        if not isinstance(snapshot, dict):
            raise InboxError("inbox_execution_stale")
        try:
            current = self.execution_authority(
                job_id=snapshot["job_id"], lease=snapshot["lease"], expected_revision=snapshot["revision"]
            )
        except (KeyError, TypeError) as exc:
            raise InboxError("inbox_execution_stale") from exc
        if snapshot.get("peer_context_revision") != current["peer_context_revision"]:
            raise InboxError("inbox_context_stale")
        # A verified progress notification may extend the same execution lease.
        snapshot = {key: value for key, value in snapshot.items() if key != "deadline_at"}
        current = {key: value for key, value in current.items() if key != "deadline_at"}
        if snapshot != current:
            raise InboxError("inbox_execution_stale")

    def read_peer_thread(self, job_id: str) -> dict[str, Any] | None:
        job = self._job_row(job_id)
        row = self._db.execute("SELECT * FROM peer_threads WHERE peer_id=?", (job["peer_id"],)).fetchone()
        return dict(row) if row is not None else None

    def read_peer_thread_by_peer(self, peer_id: int) -> dict[str, Any] | None:
        _positive(peer_id, "inbound_peer_invalid")
        row = self._db.execute("SELECT * FROM peer_threads WHERE peer_id=?", (peer_id,)).fetchone()
        return dict(row) if row is not None else None

    def forget_missing_peer_thread(
        self,
        *,
        peer_id: int,
        expected_thread_id: str,
        expected_creation_key: str,
        expected_peer_thread_revision: int,
        expected_execution_revision: int,
        missing_thread_reviewed: bool = False,
        effects_reviewed: bool = False,
    ) -> bool:
        """Forget one reviewed old binding only while the entire queue is idle."""
        _positive(peer_id, "inbound_peer_invalid")
        _token(expected_thread_id, "inbox_thread_invalid")
        _token(expected_creation_key, "inbox_peer_thread_key_invalid")
        _positive(expected_peer_thread_revision, "inbox_revision_invalid")
        _positive(expected_execution_revision, "inbox_revision_invalid")
        if missing_thread_reviewed is not True or effects_reviewed is not True:
            raise InboxError("inbox_peer_thread_forget_review_required")
        with self._write():
            if self._meta("execution_paused") != "1":
                raise InboxError("inbox_peer_thread_forget_held")
            if int(self._meta("execution_revision")) != expected_execution_revision:
                raise InboxError("inbox_execution_conflict")
            if (
                self._db.execute("SELECT 1 FROM global_slot LIMIT 1").fetchone()
                or self._db.execute("SELECT 1 FROM events WHERE state='open' LIMIT 1").fetchone()
                or self._db.execute(
                    "SELECT 1 FROM jobs WHERE state IN ('claimed','start_intent','running','needs_review') LIMIT 1"
                ).fetchone()
                or self._db.execute("SELECT 1 FROM effects WHERE attempted=1 AND verified=0 LIMIT 1").fetchone()
            ):
                raise InboxError("inbox_peer_thread_forget_held")
            mapping = self.read_peer_thread_by_peer(peer_id)
            if (
                mapping is None
                or mapping["state"] != "ready"
                or mapping["thread_id"] != expected_thread_id
                or mapping["revision"] != expected_peer_thread_revision
                or not hmac.compare_digest(mapping["creation_key"], expected_creation_key)
            ):
                raise InboxError("inbox_peer_thread_conflict")
            removed = self._db.execute(
                "DELETE FROM peer_threads WHERE peer_id=? AND state='ready' AND thread_id=? "
                "AND revision=? AND creation_key=?",
                (peer_id, expected_thread_id, expected_peer_thread_revision, expected_creation_key),
            )
            if removed.rowcount != 1:
                raise InboxError("inbox_peer_thread_conflict")
        return True

    def prepare_peer_thread(self, *, job_id: str, lease: str, expected_revision: int) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        if job["state"] != "claimed" or job["context_mode"] != "peer_v1":
            raise InboxError("inbox_peer_thread_state_invalid")
        self._require_execution(job)
        existing = self.read_peer_thread(job_id)
        if existing is not None:
            return {**existing, "created": False}
        key = secrets.token_urlsafe(32)
        with self._write(execution_job=job):
            self._db.execute(
                "INSERT INTO peer_threads(peer_id,thread_id,creation_key,state,revision) VALUES (?,NULL,?,'creating',1)",
                (job["peer_id"], key),
            )
        return {
            "peer_id": job["peer_id"],
            "thread_id": None,
            "creation_key": key,
            "state": "creating",
            "revision": 1,
            "created": True,
        }

    def rotate_peer_thread(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        expected_thread_id: str,
        expected_peer_thread_revision: int,
    ) -> dict[str, Any]:
        """Reserve a replacement for a confirmed archived or missing peer thread."""
        _token(expected_thread_id, "inbox_thread_invalid")
        _positive(expected_peer_thread_revision, "inbox_revision_invalid")
        key = secrets.token_urlsafe(32)
        with self._write():
            job = self._lease(job_id, lease, expected_revision)
            if (
                job["state"] != "claimed"
                or job["context_mode"] != "peer_v1"
                or job["thread_id"] is not None
                or job["turn_id"] is not None
                or job["execution_proof"] is not None
            ):
                raise InboxError("inbox_peer_thread_state_invalid")
            self._require_execution(job)
            self.require_client_send_allowed(job["peer_id"])
            if self._db.execute(
                "SELECT 1 FROM jobs WHERE peer_id=? AND job_id<>? AND "
                "(state IN ('claimed','start_intent','running','needs_review') "
                "OR (state='waiting_control' AND execution_proof IS NULL)) LIMIT 1",
                (job["peer_id"], job_id),
            ).fetchone():
                raise InboxError("inbox_peer_thread_recovery_required")
            changed = self._db.execute(
                "UPDATE peer_threads SET state='creating',thread_id=NULL,creation_key=?,reviewed_turn_id=NULL,revision=revision+1 "
                "WHERE peer_id=? AND state='ready' AND thread_id=? AND revision=?",
                (key, job["peer_id"], expected_thread_id, expected_peer_thread_revision),
            )
            if changed.rowcount != 1:
                raise InboxError("inbox_peer_thread_conflict")
        return {**(self.read_peer_thread(job_id) or {}), "created": True}

    def bind_peer_thread(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        creation_key: str,
        thread_id: str,
        effects_reviewed: bool = False,
        materialized: bool = True,
    ) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        if type(materialized) is not bool:
            raise InboxError("inbox_peer_thread_state_invalid")
        _token(creation_key, "inbox_peer_thread_key_invalid")
        _token(thread_id, "inbox_thread_invalid")
        existing = self.read_peer_thread(job_id)
        if existing is None or not hmac.compare_digest(existing["creation_key"], creation_key):
            raise InboxError("inbox_peer_thread_conflict")
        if existing["state"] == "ready":
            if existing["thread_id"] != thread_id:
                raise InboxError("inbox_peer_thread_conflict")
            return existing
        if existing["thread_id"] not in {None, thread_id}:
            raise InboxError("inbox_peer_thread_conflict")
        if effects_reviewed is True:
            if (
                self._meta("execution_paused") != "1"
                or job["state"] != "needs_review"
                or job["execution_proof"] != "not_started"
                or job["thread_id"] is not None
                or job["turn_id"] is not None
                or self.execution_slots()
                or self._db.execute(
                    "SELECT 1 FROM effects WHERE job_id=? AND (attempted=1 OR verified=1) LIMIT 1", (job_id,)
                ).fetchone()
            ):
                raise InboxError("inbox_peer_thread_recovery_required")
        else:
            if job["state"] != "claimed" or existing["state"] != "creating":
                raise InboxError("inbox_peer_thread_unknown")
            self._require_execution(job)
        if self._db.execute(
            "SELECT 1 FROM peer_threads WHERE thread_id=? AND peer_id<>?", (thread_id, job["peer_id"])
        ).fetchone():
            raise InboxError("inbox_peer_thread_conflict")
        with self._write(execution_job=None if effects_reviewed is True else job):
            self._db.execute(
                "UPDATE peer_threads SET state=?,thread_id=?,revision=revision+1 WHERE peer_id=?",
                ("ready" if materialized else "creating", thread_id, job["peer_id"]),
            )
        return self.read_peer_thread(job_id) or {}

    def replace_missing_peer_thread(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        expected_thread_id: str,
        expected_peer_thread_revision: int,
        thread_id: str,
        missing_thread_reviewed: bool = False,
        effects_reviewed: bool = False,
        materialized: bool = False,
    ) -> dict[str, Any]:
        """Replace only an explicitly reviewed missing, never-started peer binding."""
        job = self._lease(job_id, lease, expected_revision)
        if type(materialized) is not bool:
            raise InboxError("inbox_peer_thread_state_invalid")
        _token(expected_thread_id, "inbox_thread_invalid")
        _token(thread_id, "inbox_thread_invalid")
        _positive(expected_peer_thread_revision, "inbox_revision_invalid")
        if missing_thread_reviewed is not True or effects_reviewed is not True:
            raise InboxError("inbox_peer_thread_recovery_review_required")
        if (
            self._meta("execution_paused") != "1"
            or job["context_mode"] != "peer_v1"
            or job["state"] != "needs_review"
            or job["execution_proof"] != "not_started"
            or job["thread_id"] is not None
            or job["turn_id"] is not None
            or self.execution_slots()
            or self._db.execute("SELECT 1 FROM effects WHERE job_id=? LIMIT 1", (job_id,)).fetchone()
        ):
            raise InboxError("inbox_peer_thread_recovery_required")
        if (
            thread_id == expected_thread_id
            or self._db.execute("SELECT 1 FROM peer_threads WHERE thread_id=?", (thread_id,)).fetchone()
        ):
            raise InboxError("inbox_peer_thread_conflict")
        with self._write():
            changed = self._db.execute(
                "UPDATE peer_threads SET state='ready',thread_id=?,creation_key=?,reviewed_turn_id=NULL,revision=revision+1 "
                "WHERE peer_id=? AND (state='ready' OR (state='creation_unknown' AND ?)) "
                "AND thread_id=? AND revision=?",
                (
                    thread_id,
                    secrets.token_urlsafe(32),
                    job["peer_id"],
                    materialized is True,
                    expected_thread_id,
                    expected_peer_thread_revision,
                ),
            )
            if changed.rowcount != 1:
                raise InboxError("inbox_peer_thread_conflict")
        return self.read_peer_thread(job_id) or {}

    def mark_peer_thread_unknown(
        self, *, job_id: str, lease: str, expected_revision: int, creation_key: str
    ) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        _token(creation_key, "inbox_peer_thread_key_invalid")
        existing = self.read_peer_thread(job_id)
        if existing is None or not hmac.compare_digest(existing["creation_key"], creation_key):
            raise InboxError("inbox_peer_thread_conflict")
        if existing["state"] == "creating":
            with self._write():
                self._db.execute(
                    "UPDATE peer_threads SET state='creation_unknown',revision=revision+1 WHERE peer_id=?",
                    (job["peer_id"],),
                )
        return self.read_peer_thread(job_id) or {}

    def finish_execution(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        proof_kind: str,
        local_tasks_done: bool,
        thread_id: str | None = None,
        turn_id: str | None = None,
        terminal_status: str | None = None,
    ) -> dict[str, Any]:
        _token(lease, "inbox_lease_invalid")
        _positive(expected_revision, "inbox_revision_invalid")
        job = self._job_row(job_id)
        if not hmac.compare_digest(job["lease"], lease):
            raise InboxError("inbox_lease_mismatch")
        if local_tasks_done is not True:
            raise InboxError("inbox_execution_proof_invalid")
        if proof_kind == "start_rejected":
            if (
                job["state"] not in {"start_intent", "needs_review"}
                or job["turn_id"] is not None
                or thread_id != job["thread_id"]
                or not thread_id
                or turn_id is not None
                or terminal_status is not None
            ):
                raise InboxError("inbox_execution_proof_invalid")
            proof = "not_started"
        elif proof_kind == "not_started":
            if any(value is not None for value in (thread_id, turn_id, terminal_status)):
                raise InboxError("inbox_execution_proof_invalid")
            if job["thread_id"] is not None or job["turn_id"] is not None:
                raise InboxError("inbox_execution_proof_invalid")
            proof = "not_started"
        elif proof_kind == "terminal":
            if (
                not isinstance(thread_id, str)
                or not thread_id
                or not isinstance(turn_id, str)
                or not turn_id
                or (thread_id, turn_id) != (job["thread_id"], job["turn_id"])
                or not isinstance(terminal_status, str)
                or terminal_status not in {"completed", "failed", "interrupted"}
            ):
                raise InboxError("inbox_execution_proof_invalid")
            proof = terminal_status
        else:
            raise InboxError("inbox_execution_proof_invalid")
        if job["execution_proof"] is not None:
            if job["execution_proof"] != proof:
                raise InboxError("inbox_execution_proof_invalid")
            slot = self._db.execute("SELECT * FROM global_slot WHERE job_id=?", (job_id,)).fetchone()
            if slot is not None and slot["phase"] == "manual":
                if job["revision"] != expected_revision:
                    raise InboxError("inbox_revision_conflict")
                with self._write():
                    self._transition(job_id, "needs_review", reason_code="manual_execution_stopped")
                    self._db.execute("UPDATE jobs SET manual_recovery=0 WHERE job_id=?", (job_id,))
                    self._db.execute("DELETE FROM global_slot WHERE job_id=?", (job_id,))
            return self.read_job(job_id)
        if job["revision"] != expected_revision:
            raise InboxError("inbox_revision_conflict")
        slot = self._db.execute("SELECT * FROM global_slot WHERE job_id=?", (job["job_id"],)).fetchone()
        legacy = job["context_mode"] == "legacy" and job["state"] in ACTIVE_STATES
        if slot is None:
            if not legacy or proof_kind != "terminal":
                raise InboxError("inbox_execution_slot_mismatch")
        elif slot["job_id"] != job_id or not hmac.compare_digest(slot["lease"], lease):
            raise InboxError("inbox_execution_slot_mismatch")
        elif proof_kind == "not_started" and slot["phase"] != "claimed":
            raise InboxError("inbox_execution_proof_invalid")
        with self._write():
            # A restarted wake reaches this proof without reentering peer
            # creation. Only after its local tasks stop may creating be
            # fenced for exact reviewed recovery; retain the ID and key.
            self._db.execute(
                "UPDATE peer_threads SET state='creation_unknown',revision=revision+1 "
                "WHERE peer_id=? AND state='creating' AND ?='not_started'",
                (job["peer_id"], proof_kind),
            )
            self._db.execute(
                "UPDATE jobs SET execution_proof=?,proof_at=?,revision=revision+1,updated_at=? WHERE job_id=?",
                (proof, self._now(), self._now(), job_id),
            )
            if (job["state"] in ACTIVE_STATES and job["state"] != "needs_review") or (
                job["state"] == "waiting_control" and proof in {"failed", "interrupted"}
            ):
                self._db.execute(
                    "UPDATE jobs SET state='needs_review',reason_code='execution_stopped' WHERE job_id=?", (job_id,)
                )
            self._db.execute("DELETE FROM global_slot WHERE job_id=?", (job_id,))
            self._release_control_waiters(job["peer_id"])
        return self.read_job(job_id)

    def _transition(self, job_id: str, state: str, *, reason_code: str | None = None) -> None:
        if reason_code is not None:
            _code(reason_code)
        self._db.execute(
            "UPDATE jobs SET state=?,revision=revision+1,updated_at=?,reason_code=? WHERE job_id=?",
            (state, self._now(), reason_code, job_id),
        )

    def start_intent(self, *, job_id: str, lease: str, expected_revision: int, thread_id: str) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        if job["effects_review_required"]:
            raise InboxError("inbox_resolution_review_required")
        _token(thread_id, "inbox_thread_invalid")
        if job["state"] != "claimed":
            raise InboxError("inbox_start_state_invalid")
        self._require_execution(job)
        mapping = self.read_peer_thread(job_id)
        if (
            job["context_mode"] != "peer_v1"
            or mapping is None
            or mapping["state"] != "ready"
            or mapping["thread_id"] != thread_id
            or job["execution_proof"] is not None
        ):
            raise InboxError("inbox_peer_thread_conflict")
        with self._write(execution_job=job):
            self._transition(job_id, "start_intent")
            self._db.execute("UPDATE jobs SET thread_id=? WHERE job_id=?", (thread_id, job_id))
            self._db.execute("UPDATE global_slot SET phase='start_intent' WHERE job_id=?", (job_id,))
        return self.read_job(job_id)

    begin_start = start_intent

    def bind_turn(self, *, job_id: str, lease: str, expected_revision: int, turn_id: str) -> dict[str, Any]:
        _token(turn_id, "inbox_turn_invalid")
        job = self._job_row(job_id)
        if not isinstance(lease, str) or not hmac.compare_digest(job["lease"], lease):
            raise InboxError("inbox_lease_mismatch")
        if job["turn_id"] == turn_id:
            return self.read_job(job_id)
        job = self._lease(job_id, lease, expected_revision)
        if job["state"] not in {"start_intent", "needs_review"} or job["turn_id"] is not None:
            raise InboxError("inbox_turn_state_invalid")
        slot = self._db.execute("SELECT * FROM global_slot WHERE job_id=?", (job_id,)).fetchone()
        if slot is None or slot["phase"] != "start_intent" or job["thread_id"] is None:
            raise InboxError("inbox_execution_slot_mismatch")
        with self._write():
            # Binding a transport fact cannot revoke an existing review hold.
            self._transition(
                job_id,
                "needs_review" if job["state"] == "needs_review" else "running",
                reason_code=job["reason_code"] if job["state"] == "needs_review" else None,
            )
            self._db.execute("UPDATE jobs SET turn_id=? WHERE job_id=?", (turn_id, job_id))
            self._db.execute("UPDATE global_slot SET phase='running' WHERE job_id=?", (job_id,))
        return self.read_job(job_id)

    def release_job(self, *, job_id: str, lease: str, expected_revision: int) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        if job["state"] != "claimed":
            raise InboxError("inbox_release_unsafe")
        mapping = self.read_peer_thread(job_id)
        with self._write():
            if mapping is not None and mapping["state"] != "ready":
                self._transition(job_id, "needs_review", reason_code="peer_thread_creation_unknown")
                self._db.execute(
                    "UPDATE peer_threads SET state='creation_unknown',revision=revision+1 "
                    "WHERE peer_id=? AND state='creating'",
                    (job["peer_id"],),
                )
                self._db.execute(
                    "UPDATE jobs SET execution_proof='not_started',proof_at=? WHERE job_id=?", (self._now(), job_id)
                )
            else:
                self._transition(job_id, "released")
                self._db.execute("UPDATE events SET job_id=NULL WHERE job_id=?", (job_id,))
            self._db.execute("DELETE FROM global_slot WHERE job_id=? AND phase='claimed'", (job_id,))
        return self.read_job(job_id)

    release_claim = release_job

    def needs_review(self, *, job_id: str, lease: str, expected_revision: int, reason_code: str) -> dict[str, Any]:
        self._lease(job_id, lease, expected_revision)
        _code(reason_code)
        with self._write():
            self._transition(job_id, "needs_review", reason_code=reason_code)
        return self.read_job(job_id)

    mark_needs_review = needs_review

    def defer_failed_request(self, *, job_id: str, lease: str, expected_revision: int) -> dict[str, Any]:
        """Allow the next new input only after a proven rejected/unstarted turn.

        A stopped started turn may have an unknown CRM write even when this
        Telegram ledger is empty or contains only an ACK. It requires explicit
        cross-system review through the existing manual recovery path.
        """
        job = self._lease(job_id, lease, expected_revision)
        if (
            job["state"] != "needs_review"
            or job["execution_proof"] != "not_started"
            or job["effects_review_required"]
            or self.execution_slot(peer_id=job["peer_id"]) is not None
        ):
            raise InboxError("inbox_failure_recovery_unsafe")
        if self._db.execute(
            "SELECT 1 FROM effects WHERE job_id=? AND attempted=1 AND (verified=0 OR kind<>'ack')", (job_id,)
        ).fetchone():
            raise InboxError("inbox_failure_recovery_unsafe")
        mapping = self.read_peer_thread(job_id)
        if mapping is not None and mapping["state"] != "ready":
            raise InboxError("inbox_failure_recovery_unsafe")
        with self._write():
            self._transition(job_id, "failed_waiting_input", reason_code="retry_on_new_client_input")
            # A continuation may already have arrived while the failed turn
            # was stopping. Adopt it with the original question now; waiting
            # for another record() would strand and later replay the question.
            if self._db.execute(
                "SELECT 1 FROM events WHERE peer_id=? AND state='open' AND job_id IS NULL",
                (job["peer_id"],),
            ).fetchone():
                self._db.execute("UPDATE events SET job_id=NULL WHERE job_id=? AND state='open'", (job_id,))
        return self.read_job(job_id)

    def recover_on_startup(self) -> None:
        """Return unstarted claims; retain every potentially started/effectful job."""

        jobs = self.active_jobs()
        if not jobs:
            return
        with self._write():
            for job in jobs:
                if job["state"] == "claimed":
                    mapping = self.read_peer_thread(job["job_id"])
                    if mapping is not None and mapping["state"] in {"creating", "creation_unknown"}:
                        self._db.execute(
                            "UPDATE peer_threads SET state='creation_unknown',revision=revision+1 WHERE peer_id=?",
                            (job["peer_id"],),
                        )
                        self._transition(job["job_id"], "needs_review", reason_code="peer_thread_creation_unknown")
                        self._db.execute(
                            "UPDATE jobs SET execution_proof='not_started',proof_at=? WHERE job_id=?",
                            (self._now(), job["job_id"]),
                        )
                    else:
                        self._transition(job["job_id"], "released")
                        self._db.execute("UPDATE events SET job_id=NULL WHERE job_id=?", (job["job_id"],))
                    self._db.execute("DELETE FROM global_slot WHERE job_id=? AND phase='claimed'", (job["job_id"],))
                elif job["state"] in {"start_intent", "running"}:
                    self._transition(job["job_id"], "needs_review", reason_code="restart_outcome_unknown")

    def refresh_job(
        self, *, job_id: str, lease: str, expected_revision: int, event_ids: list[str] | None = None
    ) -> dict[str, Any]:
        """Acknowledge context reread, optionally cover more exact current events."""

        job = self._lease(job_id, lease, expected_revision)
        if job["state"] not in {"claimed", "running"}:
            raise InboxError("inbox_context_state_invalid")
        self._require_execution(job)
        current = self.read_job(job_id)["event_ids"]
        extra: list[sqlite3.Row] = []
        if event_ids is not None:
            self._event_ids(event_ids)
            if not set(current).issubset(event_ids) or len(event_ids) > 5:
                raise InboxError("inbox_context_coverage_invalid")
            for event_id in event_ids:
                row = self._event_row(event_id)
                if row["peer_id"] != job["peer_id"] or row["state"] != "open" or row["job_id"] not in {None, job_id}:
                    raise InboxError("inbox_context_coverage_invalid")
                extra.append(row)
        with self._write(execution_job=job):
            # A dry-run reservation is not an attempted external effect.  Once
            # the context is reread, retire only those harmless preparations;
            # attempted sends keep their original keys and uncertainty gates.
            self._db.execute("DELETE FROM effects WHERE job_id=? AND attempted=0", (job_id,))
            self._db.execute(
                "UPDATE jobs SET revision=revision+1,context_revision=?,updated_at=? WHERE job_id=?",
                (self._peer_revision(job["peer_id"]), self._now(), job_id),
            )
            self._db.executemany(
                "UPDATE events SET job_id=? WHERE sequence=?", [(job_id, row["sequence"]) for row in extra]
            )
        return self.read_job(job_id)

    @staticmethod
    def _event_ids(event_ids: Any) -> None:
        if not isinstance(event_ids, list) or not event_ids:
            raise InboxError("inbox_coverage_invalid")
        for event_id in event_ids:
            TelegramInbox._event_sequence(event_id)
        if len(event_ids) != len(set(event_ids)):
            raise InboxError("inbox_coverage_invalid")

    def reserve_effect(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        kind: str,
        text_sha256: str | None,
        peer_id: int,
        reply_to_message_id: int,
        effect_slot: int = 0,
    ) -> str:
        """Persist a stable key before writing; a changed body cannot replace it."""

        job = self._lease(job_id, lease, expected_revision)
        if job["state"] != "running":
            raise InboxError("inbox_effect_state_invalid")
        self.execution_authority(job_id=job_id, lease=lease, expected_revision=expected_revision)
        if not isinstance(kind, str) or kind not in EFFECT_KINDS:
            raise InboxError("inbox_effect_kind_invalid")
        if type(effect_slot) is not int or not 0 <= effect_slot <= 31:
            raise InboxError("inbox_effect_slot_invalid")
        if text_sha256 is not None and (
            not isinstance(text_sha256, str) or SHA256_PATTERN.fullmatch(text_sha256) is None
        ):
            raise InboxError("inbox_effect_digest_invalid")
        _positive(peer_id, "inbound_peer_invalid")
        _positive(reply_to_message_id, "inbound_message_invalid")
        if peer_id != job["peer_id"]:
            raise InboxError("inbox_effect_target_invalid")
        targets = {self.resolve(event_id).message_id for event_id in self.read_job(job_id)["event_ids"]}
        if reply_to_message_id not in targets:
            raise InboxError("inbox_effect_target_invalid")
        if job["context_revision"] != self._peer_revision(peer_id):
            raise InboxError("inbox_context_stale")
        old = self._db.execute(
            "SELECT * FROM effects WHERE job_id=? AND kind=? AND context_revision=? AND effect_slot=?",
            (job_id, kind, job["context_revision"], effect_slot),
        ).fetchone()
        if old is not None:
            if (old["text_sha256"], old["peer_id"], old["reply_to_message_id"]) != (
                text_sha256,
                peer_id,
                reply_to_message_id,
            ):
                raise InboxError("inbox_effect_conflict")
            self._require_no_other_unknown_effects(job_id, str(old["effect_key"]))
            return str(old["effect_key"])
        self._require_no_other_unknown_effects(job_id)
        key = "tgjob-" + hashlib.sha256(f"{job_id}:{kind}:{job['context_revision']}:{effect_slot}".encode()).hexdigest()
        with self._write(execution_job=job):
            self._db.execute(
                "INSERT INTO effects(effect_key,job_id,kind,context_revision,effect_slot,text_sha256,peer_id,"
                "reply_to_message_id,created_at,event_coverage_sha256) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    job_id,
                    kind,
                    job["context_revision"],
                    effect_slot,
                    text_sha256,
                    peer_id,
                    reply_to_message_id,
                    self._now(),
                    self._event_coverage_sha256(self.read_job(job_id)["event_ids"]),
                ),
            )
        return key

    def _require_no_other_unknown_effects(self, job_id: str, effect_key: str | None = None) -> None:
        if self._db.execute(
            "SELECT 1 FROM effects WHERE job_id=? AND attempted=1 AND verified=0 "
            "AND (? IS NULL OR effect_key<>?) LIMIT 1",
            (job_id, effect_key, effect_key),
        ).fetchone():
            raise InboxError("inbox_effect_outcome_unknown")

    def mark_effect_intent(self, effect_key: str) -> dict[str, Any]:
        effect = self.read_effect(effect_key)
        self._require_no_other_unknown_effects(effect["job_id"], effect_key)
        if effect["attempted"]:
            return effect
        with self._write():
            job = self._job_row(effect["job_id"])
            self.execution_authority(job_id=job["job_id"], lease=job["lease"], expected_revision=job["revision"])
            if effect["context_revision"] != self._peer_revision(effect["peer_id"]):
                raise InboxError("inbox_context_stale")
            self._db.execute("UPDATE effects SET attempted=1 WHERE effect_key=?", (effect_key,))
        return self.read_effect(effect_key)

    def read_effect(self, effect_key: str) -> dict[str, Any]:
        _token(effect_key, "inbox_effect_key_invalid")
        row = self._db.execute("SELECT * FROM effects WHERE effect_key=?", (effect_key,)).fetchone()
        if row is None:
            raise InboxError("inbox_effect_unavailable")
        return dict(row)

    def verify_effect(
        self, *, effect_key: str, receipt_key: str, message_id: int, verified: bool = True
    ) -> dict[str, Any]:
        """Called by bridge only after independent exact-target effect readback."""

        effect = self.read_effect(effect_key)
        _token(receipt_key, "inbox_receipt_invalid")
        _positive(message_id, "inbound_message_invalid")
        if verified is not True:
            raise InboxError("inbox_receipt_unverified")
        if effect["verified"]:
            if effect["receipt_key"] != receipt_key or effect["sent_message_id"] != message_id:
                raise InboxError("inbox_receipt_conflict")
            return effect
        other = self._db.execute("SELECT effect_key FROM effects WHERE receipt_key=?", (receipt_key,)).fetchone()
        if other is not None:
            raise InboxError("inbox_receipt_conflict")
        with self._write():
            self._db.execute(
                "UPDATE effects SET verified=1,attempted=1,receipt_key=?,sent_message_id=?,verified_at=? WHERE effect_key=?",
                (receipt_key, message_id, self._now(), effect_key),
            )
            if effect["kind"] != "handoff":
                self._db.execute(
                    "UPDATE outgoing_observations SET origin='agent' WHERE peer_id=? AND message_id=?",
                    (effect["peer_id"], message_id),
                )
        return self.read_effect(effect_key)

    def _validate_no_reply_result(
        self, job: sqlite3.Row, event_ids: list[str], reason_code: Any, human_message_ids: Any
    ) -> bool:
        if not isinstance(reason_code, str) or reason_code not in NO_REPLY_REASONS:
            raise InboxError("inbox_no_reply_reason_invalid")
        if reason_code == "human_answered":
            if (
                not isinstance(human_message_ids, list)
                or not human_message_ids
                or any(type(value) is not int for value in human_message_ids)
                or len(human_message_ids) != len(set(human_message_ids))
            ):
                raise InboxError("inbox_human_evidence_required")
            latest = max(self.resolve(event).message_id for event in event_ids)
            known = {row["message_id"] for row in self.outgoing_context(job["peer_id"]) if row["origin"] == "human"}
            if not set(human_message_ids).issubset(known) or min(human_message_ids) <= latest:
                raise InboxError("inbox_human_evidence_required")
        elif human_message_ids:
            raise InboxError("inbox_human_evidence_invalid")
        waiting_control = reason_code in {"paused", "human_takeover"}
        if waiting_control and self.client_control(job["peer_id"])["state"] != reason_code:
            raise InboxError("inbox_client_control_invalid")
        return waiting_control

    def delivered_clarification_after_pause(self, job_id: str, receipt_keys: list[str]) -> bool:
        """Acknowledge an already-delivered question without lifting client control."""
        job = self.read_job(job_id)
        return job["client_control"]["state"] in {"paused", "human_takeover"} and any(
            effect["kind"] == "clarification"
            and effect["verified"]
            and effect["context_revision"] == job["context_revision"]
            and effect["receipt_key"] in receipt_keys
            and self._effect_covers_current_content(effect, job)
            for effect in job["effects"]
        )

    def _require_receipt_coverage(
        self,
        job_id: str,
        effects: list[dict[str, Any]],
        supplied: set[str],
        *,
        expected_kind: str | None = None,
    ) -> None:
        current = self.read_job(job_id)
        answers = [
            effect
            for effect in effects
            if effect["verified"]
            and effect["receipt_key"] in supplied
            and (
                effect["kind"] in {"result", "handoff"}
                if expected_kind is None
                else effect["kind"] == expected_kind and effect["context_revision"] == current["context_revision"]
            )
        ]
        if not answers:
            raise InboxError("inbox_result_receipt_required")
        if not any(self._effect_covers_current_content(effect, current) for effect in answers):
            raise InboxError("inbox_context_stale")

    def result(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        outcome: str,
        event_ids: list[str],
        receipt_keys: list[str],
        reason_code: str | None = None,
        human_message_ids: list[int] | None = None,
        guidance_revision: int | None = None,
    ) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        if job["effects_review_required"]:
            raise InboxError("inbox_resolution_review_required")
        if job["state"] not in {"running", "needs_review"}:
            raise InboxError("inbox_result_state_invalid")
        self._event_ids(event_ids)
        if not isinstance(outcome, str) or outcome not in OUTCOMES:
            raise InboxError("inbox_outcome_invalid")
        if set(event_ids) != set(self.read_job(job_id)["event_ids"]):
            raise InboxError("inbox_coverage_invalid")
        if not isinstance(receipt_keys, list):
            raise InboxError("inbox_receipt_invalid")
        for key in receipt_keys:
            _token(key, "inbox_receipt_invalid")
        if len(receipt_keys) != len(set(receipt_keys)):
            raise InboxError("inbox_receipt_invalid")
        effects = self.read_job(job_id)["effects"]
        supplied = {
            effect["receipt_key"] for effect in effects if effect["verified"] and effect["receipt_key"] in receipt_keys
        }
        if set(receipt_keys) != supplied:
            raise InboxError("inbox_receipt_unverified")
        if any(effect["attempted"] and not effect["verified"] for effect in effects):
            raise InboxError("inbox_effect_outcome_unknown")
        expected = {"answered": "result", "awaiting_client": "clarification", "handoff": "handoff"}
        waiting_control = False
        if outcome == "no_reply_needed":
            waiting_control = self._validate_no_reply_result(job, event_ids, reason_code, human_message_ids)
            if reason_code == "already_answered":
                self._require_receipt_coverage(job_id, effects, supplied)
        else:
            if reason_code is not None:
                raise InboxError("inbox_reason_invalid")
            self._require_receipt_coverage(job_id, effects, supplied, expected_kind=expected[outcome])
        delivered_question = outcome == "awaiting_client" and self.delivered_clarification_after_pause(
            job_id, receipt_keys
        )
        if (
            (outcome != "no_reply_needed" or reason_code not in {"paused", "human_takeover", "already_answered"})
            and job["context_revision"] != self._peer_revision(job["peer_id"])
            and not delivered_question
        ):
            raise InboxError("inbox_context_stale")
        if waiting_control and any(effect["attempted"] and effect["kind"] != "ack" for effect in effects):
            raise InboxError("inbox_control_result_effects_present")
        control = self.client_control(job["peer_id"])
        consume_guidance = (
            not waiting_control
            and control["guidance_pending"]
            and type(guidance_revision) is int
            and guidance_revision == control["revision"]
            and job["context_revision"] == self._peer_revision(job["peer_id"])
        )
        with self._write():
            self._transition(job_id, "waiting_control" if waiting_control else "completed", reason_code=reason_code)
            self._db.execute("UPDATE jobs SET outcome=? WHERE job_id=?", (None if waiting_control else outcome, job_id))
            if not waiting_control:
                self._db.execute(
                    "UPDATE events SET state=?,completed_at=? WHERE job_id=?",
                    ("no_reply_needed" if outcome == "no_reply_needed" else "reply_verified", self._now(), job_id),
                )
            if consume_guidance:
                self._db.execute(
                    "UPDATE client_controls SET guidance_pending=0,guidance_count=0 WHERE peer_id=? AND revision=?",
                    (job["peer_id"], guidance_revision),
                )
            if job["manual_recovery"] and job["execution_proof"] in {"failed", "interrupted"} and not waiting_control:
                self._remember_reviewed_turn(job)
            if job["manual_recovery"] and job["execution_proof"] is not None:
                self._db.execute("DELETE FROM global_slot WHERE job_id=? AND phase='manual'", (job_id,))
            self._prune()
        return self.read_job(job_id)

    finish = result

    def _remember_reviewed_turn(self, job: sqlite3.Row) -> None:
        if job["thread_id"] and job["turn_id"] and job["execution_proof"] in {"failed", "interrupted"}:
            self._db.execute(
                "UPDATE peer_threads SET reviewed_turn_id=? WHERE peer_id=? AND thread_id=? AND state='ready'",
                (job["turn_id"], job["peer_id"], job["thread_id"]),
            )

    def resolve_job(
        self,
        *,
        job_id: str,
        lease: str,
        expected_revision: int,
        decision: str,
        effects_reviewed: bool = False,
    ) -> dict[str, Any]:
        job = self._lease(job_id, lease, expected_revision)
        if job["state"] != "needs_review" or effects_reviewed is not True:
            raise InboxError("inbox_resolution_review_required")
        if decision not in {"retry_no_effects", "continue_bound_turn"}:
            raise InboxError("inbox_resolution_invalid")
        if self._meta("execution_paused") != "1":
            raise InboxError("inbox_resolution_pause_required")
        if job["execution_proof"] is None:
            raise InboxError("inbox_execution_proof_required")
        if self.execution_slot(peer_id=job["peer_id"]) is not None:
            raise InboxError("inbox_execution_slot_mismatch")
        if self._db.execute(
            "SELECT 1 FROM effects WHERE job_id=? AND attempted=1 AND verified=0 LIMIT 1", (job_id,)
        ).fetchone():
            raise InboxError("inbox_effect_outcome_unknown")
        if decision == "continue_bound_turn":
            if job["thread_id"] is None or job["turn_id"] is None:
                raise InboxError("inbox_turn_unavailable")
            state = "running"
        else:
            if self._db.execute(
                "SELECT 1 FROM effects WHERE job_id=? AND (attempted=1 OR verified=1) LIMIT 1", (job_id,)
            ).fetchone():
                raise InboxError("inbox_retry_effects_present")
            state = "released"
        with self._write():
            self._db.execute("UPDATE jobs SET effects_review_required=0 WHERE job_id=?", (job_id,))
            self._transition(job_id, state)
            new_lease = secrets.token_urlsafe(32)
            self._db.execute(
                "UPDATE jobs SET lease=?,execution_revision=?,manual_recovery=? WHERE job_id=?",
                (new_lease, int(self._meta("execution_revision")), int(state == "running"), job_id),
            )
            if state == "released":
                self._remember_reviewed_turn(job)
                self._db.execute("DELETE FROM effects WHERE job_id=? AND attempted=0 AND verified=0", (job_id,))
                self._db.execute("UPDATE events SET job_id=NULL WHERE job_id=?", (job_id,))
            else:
                self._db.execute("INSERT INTO global_slot VALUES (?,?,?,'manual')", (job_id, job["peer_id"], new_lease))
        return self.read_job(job_id)

    def prepare_duty_startup(self, enabled: bool, *, requested_at: str | None = None) -> str | None:
        """Keep the transition boundary without opening a window before account verification."""
        now = self._now()
        current = self._meta("duty_enabled") == "1"
        last = self._db.execute(
            "SELECT opened_at,closed_at FROM duty_windows ORDER BY window_id DESC LIMIT 1"
        ).fetchone()
        earliest = last["closed_at" if enabled else "opened_at"] if last is not None else None
        if enabled and requested_at:
            requested = _timestamp(requested_at)
            if requested <= now and (earliest is None or requested >= earliest):
                return requested
        if enabled == current:
            return None
        direction = "1" if enabled else "0"
        pending = self._db.execute("SELECT value FROM metadata WHERE key='duty_startup_boundary'").fetchone()
        boundary = pending[0][2:] if pending is not None and pending[0].startswith(direction + "|") else None
        if pending is None:
            # The old key meant the inverse of the committed mode. Only
            # consider it for a transition, and apply the same window bounds.
            legacy = self._db.execute("SELECT value FROM metadata WHERE key='duty_pending_at'").fetchone()
            boundary = legacy[0] if legacy is not None else None
        if boundary is not None:
            previous = _timestamp(boundary)
            if previous <= now and (earliest is None or previous >= earliest):
                return previous
        with self._write():
            self._db.execute(
                "INSERT INTO metadata VALUES ('duty_startup_boundary', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"{direction}|{now}",),
            )
        return now

    def apply_duty_startup(
        self, enabled: bool, *, at: str | None, stops: tuple[str, ...], requested_at: str | None = None
    ) -> None:
        """Close the old window at the first applicable OFF, then apply the current mode."""
        now = self._now()
        at = now if at is None else _timestamp(at)
        cutoffs = sorted({_timestamp(stop) for stop in stops})
        latest = cutoffs[-1] if cutoffs else None
        if latest is not None and latest > now:
            raise InboxError("inbox_duty_cutoff_invalid")
        if enabled and latest is not None:
            if requested_at and _timestamp(requested_at) <= latest:
                raise InboxError("inbox_duty_start_before_stop")
            if at <= latest:
                at = now
            if at <= latest:
                raise InboxError("inbox_duty_start_before_stop")
        current = self._meta("duty_enabled") == "1"
        opened = self._db.execute("SELECT opened_at FROM duty_windows WHERE closed_at IS NULL").fetchone()
        # A new window always starts strictly after the last saved OFF, so
        # an equal cutoff belongs to the old window and is safe to apply once.
        cutoff = next((stop for stop in cutoffs if opened is not None and stop >= opened[0]), None)
        with self._write(changed_only=True):
            if current and cutoff is not None:
                self._set_duty_window(False, at=cutoff)
                current = False
            if enabled != current:
                self._set_duty_window(enabled, at=at)
            self._clear_duty_startup_boundary()

    def _set_duty_window(self, enabled: bool, *, at: str) -> None:
        if enabled:
            self._db.execute("INSERT INTO duty_windows(opened_at) VALUES (?)", (at,))
        else:
            self._db.execute(
                "UPDATE duty_windows SET closed_at=?, "
                "recovered_at=CASE WHEN opened_at=? THEN ? ELSE recovered_at END WHERE closed_at IS NULL",
                (at, at, at),
            )
        self._db.execute("UPDATE metadata SET value=? WHERE key='duty_enabled'", ("1" if enabled else "0",))

    def _clear_duty_startup_boundary(self) -> None:
        self._db.execute("DELETE FROM metadata WHERE key IN ('duty_pending_at', 'duty_startup_boundary')")

    def duty_set(self, enabled: bool, *, at: str | None = None) -> dict[str, Any]:
        if type(enabled) is not bool:
            raise InboxError("inbox_duty_invalid")
        now = self._now() if at is None else _timestamp(at)
        if enabled == (self._meta("duty_enabled") == "1"):
            return self.status()
        with self._write():
            self._set_duty_window(enabled, at=now)
            self._clear_duty_startup_boundary()
        return self.status()

    def set_execution_paused(self, *, paused: bool, expected_revision: int) -> dict[str, Any]:
        """Persist explicit executor control with a revision independent of intake."""

        if type(paused) is not bool:
            raise InboxError("inbox_execution_invalid")
        _positive(expected_revision, "inbox_execution_revision_invalid")
        if int(self._meta("execution_revision")) != expected_revision:
            raise InboxError("inbox_execution_revision_conflict")
        # An explicit pause also revokes a grant issued under that pause.
        # Once revoked, repeating it must leave the control revision alone.
        if paused == (self._meta("execution_paused") == "1") and (
            not paused
            or self._db.execute(
                "SELECT 1 FROM global_slot s JOIN jobs j ON j.job_id=s.job_id "
                "WHERE s.phase='manual' AND j.state NOT IN ('completed','released') "
                "AND j.execution_revision=? LIMIT 1",
                (expected_revision,),
            ).fetchone()
            is None
        ):
            return self.status()
        with self._write():
            if (
                not paused
                and self._db.execute(
                    "SELECT 1 FROM global_slot s JOIN jobs j ON j.job_id=s.job_id "
                    "WHERE s.phase='manual' AND j.state NOT IN ('completed','released') LIMIT 1"
                ).fetchone()
            ):
                raise InboxError("inbox_manual_recovery_active")
            self._db.execute("UPDATE metadata SET value=? WHERE key='execution_paused'", ("1" if paused else "0",))
            self._db.execute("UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='execution_revision'")
        return self.status()

    def duty_windows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._db.execute("SELECT * FROM duty_windows ORDER BY window_id")]

    def recovery_windows(self) -> list[dict[str, Any]]:
        return [
            {**dict(row), "started_at": row["opened_at"], "ended_at": row["closed_at"]}
            for row in self._db.execute(
                "SELECT * FROM duty_windows WHERE closed_at IS NULL OR recovered_at IS NULL ORDER BY window_id"
            )
        ]

    def duty_classification(self, received_at: str, *, timestamp_precision: str = "exact") -> str:
        """Retain partially covered Telegram seconds, without rounding duty."""

        if not isinstance(timestamp_precision, str) or timestamp_precision not in {"exact", "second"}:
            raise InboxError("inbox_timestamp_precision_invalid")
        at = _timestamp(received_at)
        if timestamp_precision == "exact":
            allowed = (
                self._db.execute(
                    "SELECT 1 FROM duty_windows WHERE opened_at<=? AND (closed_at IS NULL OR closed_at>?) LIMIT 1",
                    (at, at),
                ).fetchone()
                is not None
            )
            return "allowed" if allowed else "excluded"
        start = datetime.fromisoformat(at).replace(microsecond=0)
        end = start + timedelta(seconds=1)
        windows = list(
            self._db.execute(
                "SELECT opened_at,closed_at FROM duty_windows WHERE opened_at<? "
                "AND (closed_at IS NULL OR (closed_at>opened_at AND closed_at>?)) ORDER BY opened_at",
                (_timestamp(end), _timestamp(start)),
            )
        )
        if not windows:
            return "excluded"
        covered_to = start
        for window in windows:
            lower = max(start, datetime.fromisoformat(window["opened_at"]))
            upper = end if window["closed_at"] is None else min(end, datetime.fromisoformat(window["closed_at"]))
            if lower > covered_to:
                return "ambiguous"
            covered_to = max(covered_to, upper)
        return "allowed" if covered_to >= end else "ambiguous"

    def recovery_allowed(self, received_at: str, *, timestamp_precision: str = "exact") -> bool:
        return self.duty_classification(received_at, timestamp_precision=timestamp_precision) != "excluded"

    def mark_window_recovered(self, window_id: int) -> None:
        _positive(window_id, "inbox_window_invalid")
        if self._db.execute("SELECT 1 FROM duty_windows WHERE window_id=?", (window_id,)).fetchone() is None:
            raise InboxError("inbox_window_unavailable")
        with self._write():
            self._db.execute("UPDATE duty_windows SET recovered_at=? WHERE window_id=?", (self._now(), window_id))

    def checkpoint(self, peer_id: int, message_id: int | None = None, received_at: str | None = None) -> int | None:
        _positive(peer_id, "inbound_peer_invalid")
        if message_id is None:
            row = self._db.execute("SELECT message_id FROM checkpoints WHERE peer_id=?", (peer_id,)).fetchone()
            return 0 if row is None else int(row[0])
        _positive(message_id, "inbound_message_invalid")
        at = self._now() if received_at is None else _timestamp(received_at)
        with self._write():
            self._db.execute(
                "INSERT INTO checkpoints VALUES (?,?,?) ON CONFLICT(peer_id) DO UPDATE SET "
                "message_id=excluded.message_id,received_at=excluded.received_at WHERE excluded.message_id>checkpoints.message_id",
                (peer_id, message_id, at),
            )
        return None

    def advance_checkpoint(self, peer_id: int, message_id: int, received_at: str | None = None) -> None:
        self.checkpoint(peer_id, message_id, received_at)

    def checkpoints(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._db.execute("SELECT * FROM checkpoints ORDER BY peer_id")]

    def reconciliation_cursor(self) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT peer_id,message_id,received_at FROM reconciliation_cursor WHERE singleton=1"
        ).fetchone()
        return None if row is None else dict(row)

    def set_reconciliation_cursor(self, peer_id: int, message_id: int, received_at: str) -> None:
        _positive(peer_id, "inbound_peer_invalid")
        _positive(message_id, "inbound_message_invalid")
        at = _timestamp(received_at)
        new = {"peer_id": peer_id, "message_id": message_id, "received_at": at}
        if self.reconciliation_cursor() == new:
            return
        with self._write():
            self._db.execute(
                "INSERT INTO reconciliation_cursor VALUES (1,?,?,?) ON CONFLICT(singleton) DO UPDATE SET "
                "peer_id=excluded.peer_id,message_id=excluded.message_id,received_at=excluded.received_at",
                (peer_id, message_id, at),
            )

    def clear_reconciliation_cursor(self) -> None:
        if self.reconciliation_cursor() is None:
            return
        with self._write():
            self._db.execute("DELETE FROM reconciliation_cursor")

    def _gap(self, peer_id: int, message_id: int, at: str, reason_code: str) -> None:
        # Prefer exact admission failures over continuation and review markers.
        # Retain the earliest missing message until its locator or checkpoint is durable.
        self._db.execute(
            "INSERT INTO gaps VALUES (?,?,?,?) ON CONFLICT(peer_id) DO UPDATE SET "
            "message_id=excluded.message_id,received_at=excluded.received_at,reason_code=excluded.reason_code "
            "WHERE (excluded.reason_code NOT IN (?,?), excluded.message_id) "
            "< (gaps.reason_code NOT IN (?,?), gaps.message_id) "
            "OR (excluded.reason_code IN (?,?) AND excluded.message_id>gaps.message_id "
            "AND (EXISTS (SELECT 1 FROM events WHERE peer_id=gaps.peer_id AND message_id=gaps.message_id) "
            "OR EXISTS (SELECT 1 FROM checkpoints WHERE peer_id=gaps.peer_id AND message_id>=gaps.message_id)))",
            (
                peer_id,
                message_id,
                at,
                reason_code,
                *_ADMISSION_GAP_REASONS,
                *_ADMISSION_GAP_REASONS,
                *_ADMISSION_GAP_REASONS,
            ),
        )

    def mark_gap(self, *, peer_id: int, message_id: int, received_at: str, reason_code: str) -> None:
        _positive(peer_id, "inbound_peer_invalid")
        _positive(message_id, "inbound_message_invalid")
        _code(reason_code)
        at = _timestamp(received_at)
        with self._write():
            self._gap(peer_id, message_id, at, reason_code)

    def gaps(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._db.execute("SELECT * FROM gaps ORDER BY received_at,peer_id")]

    def uncovered_admission_gap_reason(self) -> str | None:
        """Find a known missed event in an open or unrecovered duty window."""
        row = self._db.execute(
            "SELECT g.reason_code FROM gaps g LEFT JOIN checkpoints c USING(peer_id) "
            "WHERE g.reason_code IN (?,?) "
            "AND (c.message_id IS NULL OR c.message_id<g.message_id) "
            "AND EXISTS (SELECT 1 FROM duty_windows w WHERE (w.closed_at IS NULL OR w.recovered_at IS NULL) "
            "AND (w.closed_at IS NULL OR w.closed_at>g.received_at) "
            "AND (w.opened_at<=g.received_at OR (g.reason_code='capacity' "
            "AND substr(w.opened_at,1,19)=substr(g.received_at,1,19)))) "
            "ORDER BY g.received_at,g.peer_id LIMIT 1",
            _ADMISSION_GAP_REASONS,
        ).fetchone()
        return None if row is None else str(row[0])

    def clear_gap(self, *, peer_id: int, through_message_id: int) -> None:
        _positive(peer_id, "inbound_peer_invalid")
        _positive(through_message_id, "inbound_message_invalid")
        with self._write():
            self._db.execute("DELETE FROM gaps WHERE peer_id=? AND message_id<=?", (peer_id, through_message_id))

    def open_incident(self, reason_code: str) -> dict[str, Any]:
        _code(reason_code)
        old = self._db.execute(
            "SELECT * FROM incidents WHERE reason_code=? AND recovered_at IS NULL", (reason_code,)
        ).fetchone()
        if old is not None:
            return dict(old)
        with self._write():
            return self._create_incident(reason_code)

    def _create_incident(self, reason_code: str) -> dict[str, Any]:
        incident = "incident-" + secrets.token_hex(16)
        self._db.execute(
            "INSERT INTO incidents(incident_id,reason_code,opened_at) VALUES (?,?,?)",
            (incident, reason_code, self._now()),
        )
        return self.read_incident(incident)

    def read_incident(self, incident_id: str) -> dict[str, Any]:
        _token(incident_id, "inbox_incident_invalid")
        row = self._db.execute("SELECT * FROM incidents WHERE incident_id=?", (incident_id,)).fetchone()
        if row is None:
            raise InboxError("inbox_incident_unavailable")
        return dict(row)

    def recover_incident(self, incident_id: str) -> dict[str, Any]:
        old = self.read_incident(incident_id)
        if old["recovered_at"] is None:
            with self._write():
                return self._recover_incident(old)
        return old

    def _recover_incident(self, incident: dict[str, Any]) -> dict[str, Any]:
        if incident["recovered_at"] is None:
            self._db.execute(
                "UPDATE incidents SET recovered_at=? WHERE incident_id=?", (self._now(), incident["incident_id"])
            )
        return self.read_incident(incident["incident_id"])

    def pending_notifications(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row in self._db.execute(
            "SELECT * FROM incidents WHERE opened_receipt IS NULL OR (recovered_at IS NOT NULL AND recovery_receipt IS NULL) "
            "ORDER BY opened_at,rowid"
        ):
            if row["opened_receipt"] is None:
                result.append(
                    {
                        **dict(row),
                        "notification_id": row["incident_id"] + "-error",
                        "kind": "error",
                        "code": row["reason_code"],
                    }
                )
            if (
                row["recovered_at"] is not None
                and row["recovery_receipt"] is None
                and row["opened_receipt"] is not None
            ):
                result.append(
                    {
                        **dict(row),
                        "notification_id": row["incident_id"] + "-recovery",
                        "kind": "recovery",
                        "code": row["reason_code"],
                    }
                )
        return result

    def set_health(self, component: str, state: str, error_code: str | None = None) -> dict[str, Any]:
        if not isinstance(component, str) or component not in {"codex", "telegram", "intake"}:
            raise InboxError("inbox_health_component_invalid")
        if not isinstance(state, str) or state not in {
            "running",
            "ready",
            "waiting_thread",
            "held",
            "paused",
            "offline",
            "connected",
        }:
            raise InboxError("inbox_health_state_invalid")
        if error_code is not None:
            _code(error_code)
            if len(error_code) > 80:
                raise InboxError("inbox_reason_invalid")
        if state in {"held", "offline"} and error_code is None:
            error_code = component + "_" + state
        old = self._db.execute("SELECT * FROM health WHERE component=?", (component,)).fetchone()
        if old is not None and (old["state"], old["error_code"]) == (state, error_code):
            return self.health()
        with self._write():
            # Incident transitions and their health pointer must commit together.
            # Public incident methods own standalone transactions, so use only
            # private mutations inside this transaction.
            cause = _health_incident_cause(component, error_code)
            incident: dict[str, Any] | None = None
            if old is not None and old["incident_id"] is not None:
                previous = self.read_incident(old["incident_id"])
                if _health_incident_cause(component, old["error_code"]) == cause:
                    # Preserve the legacy ID and receipts for equivalent causes.
                    incident = previous
                else:
                    self._recover_incident(previous)
            if cause is not None and (incident is None or incident["recovered_at"] is not None):
                existing = self._db.execute(
                    "SELECT * FROM incidents WHERE reason_code=? AND recovered_at IS NULL", (cause,)
                ).fetchone()
                incident = dict(existing) if existing is not None else self._create_incident(cause)
            self._db.execute(
                "INSERT INTO health VALUES (?,?,?,?) ON CONFLICT(component) DO UPDATE SET "
                "state=excluded.state,error_code=excluded.error_code,incident_id=excluded.incident_id",
                (component, state, error_code, None if incident is None else incident["incident_id"]),
            )
        return self.health()

    def health(self) -> dict[str, Any]:
        return {
            row["component"]: {"state": row["state"], "error_code": row["error_code"]}
            for row in self._db.execute("SELECT * FROM health ORDER BY component")
        }

    def notification_verified(self, notification_id: str, receipt_key: str) -> None:
        _token(notification_id, "inbox_notification_invalid")
        if notification_id.endswith("-error"):
            incident, recovery = notification_id.removesuffix("-error"), False
        elif notification_id.endswith("-recovery"):
            incident, recovery = notification_id.removesuffix("-recovery"), True
        else:
            raise InboxError("inbox_notification_invalid")
        self.mark_notification(incident_id=incident, recovery=recovery, receipt_key=receipt_key)

    def mark_notification(self, *, incident_id: str, recovery: bool, receipt_key: str) -> None:
        old = self.read_incident(incident_id)
        _token(receipt_key, "inbox_receipt_invalid")
        if type(recovery) is not bool or (recovery and (old["recovered_at"] is None or old["opened_receipt"] is None)):
            raise InboxError("inbox_notification_state_invalid")
        field = "recovery_receipt" if recovery else "opened_receipt"
        if old[field] is not None:
            if old[field] != receipt_key:
                raise InboxError("inbox_receipt_conflict")
            return
        with self._write():
            self._db.execute(f"UPDATE incidents SET {field}=? WHERE incident_id=?", (receipt_key, incident_id))

    def _prune(self) -> int:
        cutoff = _timestamp(datetime.fromisoformat(self._now()) - timedelta(seconds=self._retention_seconds))
        # Recovery may encounter an old completed locator again until history
        # has durably covered it. Keep its dedup evidence in the meantime.
        removed = self._db.execute(
            "DELETE FROM events WHERE completed_at IS NOT NULL AND completed_at<? "
            "AND NOT EXISTS (SELECT 1 FROM global_slot WHERE global_slot.job_id=events.job_id) "
            "AND EXISTS (SELECT 1 FROM checkpoints WHERE checkpoints.peer_id=events.peer_id "
            "AND checkpoints.message_id>=events.message_id)",
            (cutoff,),
        ).rowcount
        self._db.execute(
            "DELETE FROM jobs WHERE state IN ('completed','released','retired','failed_waiting_input') AND updated_at<? "
            "AND NOT EXISTS (SELECT 1 FROM global_slot WHERE global_slot.job_id=jobs.job_id) "
            "AND NOT EXISTS (SELECT 1 FROM events WHERE events.job_id=jobs.job_id)",
            (cutoff,),
        )
        self._db.execute("DELETE FROM duty_windows WHERE closed_at<? AND recovered_at IS NOT NULL", (cutoff,))
        self._db.execute("DELETE FROM incidents WHERE recovered_at<? AND recovery_receipt IS NOT NULL", (cutoff,))
        self._db.execute(
            "DELETE FROM outgoing_observations WHERE observed_at<? AND NOT EXISTS "
            "(SELECT 1 FROM jobs WHERE jobs.peer_id=outgoing_observations.peer_id "
            "AND jobs.state IN ('claimed','start_intent','running','needs_review'))",
            (cutoff,),
        )
        return removed

    def prune(self) -> int:
        with self._write():
            return self._prune()
