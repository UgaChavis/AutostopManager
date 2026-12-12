"""Offline round trips and crash boundaries of the optional work transport ledger."""

import asyncio
from pathlib import Path
import runpy

import pytest

from autostop_manager import telegram_bridge as bridge
from autostop_manager.telegram_inbox import InboxError, TelegramInbox
from test_telegram_bridge_durable import Client, _job, _message, _runtime, _send


migrate = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/migrate-work-telegram-receipts.py"))[
    "migrate"
]


@pytest.fixture
def stopped(tmp_path):
    directory = tmp_path / "state"
    with TelegramInbox(directory / "inbound.sqlite3") as inbox:
        inbox.bind_work_account(900)
        inbox.set_execution_paused(paused=True, expected_revision=1)
    records = {
        "key-a": {"operation": "send_text", "message_id": 0, "work_direct": True, "peer_id": 41},
        "key-b": {"operation": "send_photo", "message_id": 99, "peer_id": 41},
        "key-c": {"operation": "download_media", "message_id": 99, "peer_id": 42},
        "key-d": {"operation": "send_owner_notification", "target_role": "owner", "message_id": 4},
    }
    bridge._save_idempotency(directory / "idempotency.json", records)
    return directory, records


def test_receipt_round_trip_keeps_unresolved_and_non_job_keys(stopped):
    directory, records = stopped
    assert migrate(directory, "sqlite") == migrate(directory, "sqlite") == len(records)
    with pytest.raises(bridge.BridgeError, match="idempotency_state_invalid"):
        bridge._load_idempotency(directory / "idempotency.json")
    with TelegramInbox(directory / "inbound.sqlite3") as inbox:
        config = bridge._select_receipts(bridge.TelegramConfig(123456, "a" * 32, state_dir=directory), inbox)
        assert config.receipts is inbox
        assert inbox.transport_receipts() == records
        assert set(inbox.transport_receipts(key="key-a", message_id=99)) == {"key-a", "key-b", "key-c"}
        assert bridge._native_outgoing_origins(config, 41)[1]
        with pytest.raises(bridge.BridgeError, match="work_direct_message_already_claimed"):
            bridge._persist_delivery(inbox, "key-a", records["key-a"], message_id=99)
        records["key-new"] = {"operation": "send_document", "peer_id": 43, "message_id": 50}
        inbox.save_transport_receipt("key-new", records["key-new"])
        with pytest.raises(InboxError):
            migrate(directory, "json")
    assert migrate(directory, "json") == len(records)
    assert bridge._load_idempotency(directory / "idempotency.json") == records
    with TelegramInbox(directory / "inbound.sqlite3") as inbox:
        assert inbox.receipt_store_id() is None


def test_receipt_cutover_interruption_requires_exact_equality(stopped, monkeypatch):
    directory, records = stopped
    path = directory / "idempotency.json"
    with monkeypatch.context() as patch:

        def interrupted(*args):
            raise OSError("synthetic interruption")

        patch.setattr(bridge, "_publish_synced_file", interrupted)
        with pytest.raises(OSError):
            migrate(directory, "sqlite")
    assert bridge._load_idempotency(path) == records
    with TelegramInbox(directory / "inbound.sqlite3") as inbox:
        with pytest.raises(bridge.BridgeError):
            bridge._select_receipts(bridge.TelegramConfig(123456, "a" * 32, state_dir=directory), inbox)
    bridge._save_idempotency(path, {})
    for target in ("sqlite", "json"):
        with pytest.raises(InboxError, match="migration_conflict"):
            migrate(directory, target)
    bridge._save_idempotency(path, records)
    assert migrate(directory, "sqlite") == len(records)
    with monkeypatch.context() as patch:
        patch.setattr(TelegramInbox, "retire_transport_receipts", interrupted)
        with pytest.raises(OSError):
            migrate(directory, "json")
    assert migrate(directory, "json") == len(records)
    assert bridge._load_idempotency(path) == records


@pytest.mark.parametrize("failure", ["intent", "provider", "verification", "none"])
def test_sql_receipts_atomic_with_job_intent_and_verification(tmp_path, monkeypatch, failure):
    async def scenario():
        config, monitor = _runtime(tmp_path)
        inbox = monitor.inbox
        try:
            inbox.bind_work_account(900)
            ident = inbox.import_transport_receipts({})
            bridge._save_idempotency(config.state_dir / "idempotency.json", ["transport_receipts_v1", ident])
            config = bridge._select_receipts(config, inbox)
            message = _message(100)
            monitor.record(message)
            job = _job(monitor)
            client = Client([message])
            dry = await _send(client, config, monitor, job, kind="result", text="reply")
            key = dry["idempotency_key"]

            def interrupted(*args, **kwargs):
                raise OSError("synthetic interruption")

            if failure == "intent":
                monkeypatch.setattr(inbox, "save_transport_receipt", interrupted)
            if failure == "verification":
                monkeypatch.setattr(inbox, "verify_effect", interrupted)
            if failure == "provider":
                client.fail_send = True
            send = _send(client, config, monitor, job, kind="result", text="reply", mode="apply", dry=dry)
            if failure == "none":
                assert (await send)["verified"]
            else:
                with pytest.raises(OSError):
                    await send
            effect = inbox.read_effect(key)
            ledger = inbox.transport_receipts()
            assert bool(effect["attempted"]) == (failure != "intent") == (key in ledger)
            assert bool(effect["verified"]) == (failure == "none")
            if failure != "intent":
                assert ledger[key]["readback_verified"] == (failure == "none")
                assert bool(ledger[key]["message_id"]) == (failure != "provider")
            if failure == "provider":
                with pytest.raises(bridge.BridgeError, match="uncertain"):
                    await _send(client, config, monitor, job, kind="result", text="reply", mode="apply", dry=dry)
                assert client.sent == 1
        finally:
            inbox.close()

    asyncio.run(scenario())
