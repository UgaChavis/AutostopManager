#!/usr/bin/env python3
"""Switch a stopped, paused work account between JSON and SQLite receipts."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

if __name__ == "__main__":
    # The installed Work release must still match its manifest after this command.
    sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autostop_manager import telegram_bridge as bridge
from autostop_manager.telegram_inbox import InboxError, TelegramInbox, read_work_account_binding


def migrate(directory: Path, target: str) -> int:
    path = directory / "idempotency.json"
    database = directory / "inbound.sqlite3"
    if (
        target not in ("sqlite", "json")
        or directory.resolve(strict=True) != directory
        or not path.is_file()
        or read_work_account_binding(database)[0] is None
    ):
        raise InboxError("inbox_receipt_migration_invalid")

    # The daemon and login procedure use the same exclusive writer lock.
    with TelegramInbox(database) as inbox:
        if not inbox.status()["execution_paused"] or inbox.execution_slots():
            raise InboxError("inbox_receipt_migration_busy")
        store_id = inbox.receipt_store_id()
        if store_id is not None and bridge._read_receipt_file(path) == ["transport_receipts_v1", store_id]:
            records = inbox.transport_receipts()
            if target == "sqlite":
                return len(records)
            # Publish and independently reopen the complete legacy file first.
            bridge._save_idempotency(path, records)
        records = bridge._load_idempotency(path)
        if store_id is not None and records != inbox.transport_receipts():
            raise InboxError("inbox_receipt_migration_conflict")
        if target == "sqlite":
            store_id = store_id or inbox.import_transport_receipts(records)
            # A pre-migration binary rejects a non-object ledger. It must never
            # treat the archived JSON as current after new SQLite writes.
            marker = ["transport_receipts_v1", store_id]
            bridge._save_idempotency(path, marker)
            if bridge._read_receipt_file(path) != marker:
                raise InboxError("inbox_receipt_migration_conflict")
        elif store_id is not None:
            inbox.retire_transport_receipts(records)
        return len(records)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--to", required=True, choices=("sqlite", "json"))
    args = parser.parse_args()
    try:
        count = migrate(args.state_dir, args.to)
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error, bridge.BridgeError):
        print("work_telegram_receipt_migration_failed=true", file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "storage": args.to, "receipts": count}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
