from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import hmac
import json
import os
import sqlite3
from pathlib import Path
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon.tl.types import InputPeerUser, User as TelegramUser
from test_telegram_bridge import _minimal_pdf

from autostop_manager import telegram_bridge as bridge
from autostop_manager.telegram_inbox import InboxError, TelegramInbox


REVISION = "a" * 40


class User(int):
    """Full synthetic Telegram user that remains comparable to test peer IDs."""

    def __new__(cls, peer):
        value = super().__new__(cls, peer)
        value.id, value.bot, value.min = peer, False, False
        return value


@pytest.fixture(autouse=True)
def synthetic_state_request(monkeypatch):
    monkeypatch.setattr(bridge, "_load_reconciliation_state_request", object)


def _message(identifier: int, *, peer: int = 42, out: bool = False, text: str = "request", at=None, reply=0):
    peer = int(peer)
    message = SimpleNamespace(
        id=identifier,
        chat_id=peer,
        is_private=True,
        out=out,
        sender_id=None if out else peer,
        sender=None if out else User(peer),
        chat=TelegramUser(peer, access_hash=peer + 1000),
        message=text,
        date=at or datetime.now(UTC),
        media=None,
        reply_to_msg_id=reply,
    )

    async def input_chat():
        return peer

    message.get_input_chat = input_chat
    return message


class Client:
    def __init__(self, messages):
        self.messages = {message.id: message for message in messages}
        self.sent = 0
        self.fail_send = False
        self.update_revision = 1

    async def __call__(self, _request):
        return SimpleNamespace(pts=self.update_revision, qts=0, seq=self.update_revision)

    async def get_messages(self, _entity, *, ids=None, limit=None, offset_id=None):
        if isinstance(ids, list):
            return [self.messages.get(identifier) for identifier in ids]
        if ids is not None:
            return self.messages.get(ids)
        rows = sorted(
            (message for message in self.messages.values() if offset_id is None or message.id < offset_id),
            key=lambda message: message.id,
            reverse=True,
        )
        return rows[:limit]

    async def send_message(self, entity, text, **kwargs):
        self.sent += 1
        if self.fail_send:
            raise OSError("network lost")
        identifier = max(self.messages, default=0) + 1
        peer = getattr(entity, "id", getattr(entity, "user_id", entity))
        result = _message(identifier, peer=peer, out=True, text=text, reply=kwargs.get("reply_to", 0))
        self.messages[identifier] = result
        self.update_revision += 1
        return result

    async def iter_dialogs(self, *, limit, **kwargs):
        peers = sorted({message.chat_id for message in self.messages.values()})
        offset = kwargs.get("offset_peer")
        if offset:
            peers = [peer for peer in peers if peer > offset]
        for peer in peers[:limit]:
            latest = max(
                (message for message in self.messages.values() if message.chat_id == peer), key=lambda item: item.id
            )
            yield SimpleNamespace(id=peer, is_user=True, entity=User(peer), message=latest)

    async def iter_messages(self, entity, *, min_id, reverse, limit):
        assert reverse is True
        rows = sorted(
            (message for message in self.messages.values() if message.chat_id == entity and message.id > min_id),
            key=lambda item: item.id,
        )
        for message in rows[:limit]:
            yield message


class DateOrderedClient(Client):
    def __init__(self, messages):
        super().__init__(messages)
        self.dialog_calls = []

    async def iter_dialogs(self, *, limit, **kwargs):
        latest = {
            peer: max(
                (message for message in self.messages.values() if message.chat_id == peer), key=lambda row: row.id
            )
            for peer in {message.chat_id for message in self.messages.values()}
        }
        peers = sorted(latest, key=lambda peer: (latest[peer].date, latest[peer].id), reverse=True)
        if kwargs.get("offset_date") is not None:
            peers = [
                peer
                for peer in peers
                if (latest[peer].date, latest[peer].id) < (kwargs["offset_date"], kwargs["offset_id"])
            ]
        self.dialog_calls.append(peers[:limit])
        for peer in peers[:limit]:
            yield SimpleNamespace(id=peer, is_user=True, entity=User(peer), message=latest[peer])


class MediaClient(Client):
    async def send_file(self, entity, upload, *, caption, **kwargs):
        content = upload.read()
        message = await self.send_message(entity, caption, reply_to=kwargs.get("reply_to", 0))
        message.media = SimpleNamespace()
        message.file = SimpleNamespace(
            name=upload.name,
            mime_type="application/pdf" if kwargs.get("force_document") else "image/jpeg",
            size=len(content),
        )
        message.document = SimpleNamespace(attributes=[])
        message.synthetic_content = content
        return message

    async def download_media(self, message, *, file):
        assert file is bytes
        return message.synthetic_content


class MarkdownDefaultClient(MediaClient):
    """Emulate the SDK's default rendering unless explicitly disabled."""

    @staticmethod
    def rendered(text, kwargs):
        return text if kwargs.get("parse_mode", "markdown") is None else text.strip().replace("**", "").replace("_", "")

    async def send_message(self, entity, text, **kwargs):
        return await Client.send_message(self, entity, self.rendered(text, kwargs), **kwargs)

    async def send_file(self, entity, upload, *, caption, **kwargs):
        content = upload.read()
        message = await Client.send_message(
            self, entity, self.rendered(caption, kwargs), reply_to=kwargs.get("reply_to", 0)
        )
        message.media = SimpleNamespace()
        message.file = SimpleNamespace(
            name=upload.name,
            mime_type="application/pdf" if kwargs.get("force_document") else "image/jpeg",
            size=len(content),
        )
        message.document = SimpleNamespace(attributes=[])
        message.synthetic_content = content
        return message


class ReadbackClient(MediaClient):
    def __init__(self, messages):
        super().__init__(messages)
        self.fail_readback = False
        self.lose_text_response = False
        self.lose_file_response = False
        self.downloads = 0
        self.reads = []

    async def get_messages(self, entity, *, ids=None, limit=None):
        self.reads.append((entity, ids))
        message = await super().get_messages(entity, ids=ids, limit=limit)
        rows = message if isinstance(message, list) else [message]
        if ids is not None and any(row is not None and row.out for row in rows) and self.fail_readback:
            raise OSError("synthetic readback loss")
        return message

    async def send_message(self, entity, text, **kwargs):
        message = await super().send_message(entity, text, **kwargs)
        if self.lose_text_response:
            raise OSError("synthetic response loss")
        return message

    async def send_file(self, entity, upload, **kwargs):
        message = await super().send_file(entity, upload, **kwargs)
        if self.lose_file_response:
            raise OSError("synthetic response loss")
        return message

    async def download_media(self, message, *, file):
        self.downloads += 1
        return await super().download_media(message, file=file)

    async def iter_messages(self, *_args, **_kwargs):
        raise AssertionError("effect readback must not scan history")
        yield


def _runtime(tmp_path, *, max_events=10000):
    state = tmp_path / "state"
    inbox = TelegramInbox(state / "inbound.sqlite3", max_open_events=max_events)
    inbox.duty_set(True, at=(datetime.now(UTC) - timedelta(hours=1)).isoformat())
    monitor = bridge.DurableInboundMonitor(inbox, enabled=True)
    # These offline clients model a verified, stable transport observer.
    monitor.reconciliation_transport_hook = lambda: True
    config = bridge.TelegramConfig(
        123456, "a" * 32, state_dir=state, session_path=state / "account", socket_path=tmp_path / "bridge.sock"
    )
    return config, monitor


def _job(monitor, *, running=True):
    job = monitor.inbox.claim(instruction_root="/test/snapshot", instruction_revision=REVISION)
    assert job is not None
    if running:
        mapping = monitor.inbox.prepare_peer_thread(
            job_id=job["job_id"], lease=job["lease"], expected_revision=job["revision"]
        )
        if mapping["state"] != "ready":
            monitor.inbox.bind_peer_thread(
                job_id=job["job_id"],
                lease=job["lease"],
                expected_revision=job["revision"],
                creation_key=mapping["creation_key"],
                thread_id="test-thread",
            )
        job = monitor.inbox.start_intent(
            job_id=job["job_id"], lease=job["lease"], expected_revision=job["revision"], thread_id="test-thread"
        )
        job = monitor.inbox.bind_turn(
            job_id=job["job_id"], lease=job["lease"], expected_revision=job["revision"], turn_id="test-turn"
        )
    return job


def test_context_cleanup_preserves_other_active_peers_without_loading_their_jobs(tmp_path, monkeypatch):
    _, monitor = _runtime(tmp_path)
    with monitor.inbox as inbox:
        for peer in (42, 43):
            inbox.record(peer, 1)
        first, second = _job(monitor, running=False), _job(monitor, running=False)
        monitor.begin_context(first)
        monitor.context_jobs["inactive"] = {"peer": 44}
        for peer in range(44, 107):
            monitor.context_messages[peer] = {}

        def unexpected_read(job_id):
            pytest.fail(f"context cleanup loaded job {job_id}")

        monkeypatch.setattr(inbox, "read_job", unexpected_read)
        monitor.begin_context(second)
        monitor.remember_context(_message(2, peer=107))
        assert set(monitor.context_jobs) == {first["job_id"], second["job_id"]}
        assert {42, 43, 107} <= monitor.context_messages.keys()
        assert 44 not in monitor.context_messages


async def _read_full_history_and_confirm(client, config, monitor, job):
    request = {
        "operation": "read",
        "peer": str(job["peer_id"]),
        "limit": 100,
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
    }
    while True:
        page = await bridge._handle_operation(client, config, request, inbound_monitor=monitor)
        if not page["has_more"]:
            break
        request["before_message_id"] = page["next_before_message_id"]
        request["history_receipt"] = page["history_receipt"]
    await bridge._handle_operation(
        client,
        config,
        {
            "operation": "job_history_confirm",
            "job_id": job["job_id"],
            "lease": job["lease"],
            "expected_revision": job["revision"],
            "history_receipt": page["history_receipt"],
        },
        inbound_monitor=monitor,
    )
    return page


async def _send(client, config, monitor, job, *, kind, text, mode="dry_run", dry=None, slot=0):
    context = monitor.context_jobs.get(job["job_id"])
    if (
        mode == "dry_run"
        and kind != "handoff"
        and (context is None or not context["complete"] or context["revision"] != job["context_revision"])
    ):
        await _read_full_history_and_confirm(client, config, monitor, job)
    request = {
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
        "kind": kind,
        "effect_slot": slot,
    }
    if dry:
        request["contract_token"] = dry["contract_token"]
    return await bridge._handle_send_text_to_entity(
        client,
        config,
        request,
        entity=User(42),
        target={"id": 42, "kind": "private"},
        text=text,
        mode=mode,
        idempotency_key=dry["idempotency_key"] if dry else "",
        reply_to_message_id=100,
        inbound_monitor=monitor,
    )


async def _readback(client, config, monitor, job, effect_key, **params):
    return await bridge._handle_operation(
        client,
        config,
        {
            "operation": "job_effect_readback",
            "job_id": job["job_id"],
            "lease": job["lease"],
            "expected_revision": job["revision"],
            "effect_key": effect_key,
        }
        | params,
        inbound_monitor=monitor,
    )


class ColdPeerClient(Client):
    """Telegram returns message IDs and access hashes without warming numeric lookups."""

    def __init__(self, source):
        super().__init__([source])
        self.contacts = set()
        self.address = TelegramUser(42, access_hash=1042, contact=False)
        self.dialog = SimpleNamespace(id=42, is_user=True, entity=self.address)
        self.dialog_reads = []
        self.message_reads = []
        self._autostop_cached_me = TelegramUser(900, is_self=True)

    async def get_entity(self, identifier):
        assert type(identifier) is int
        raise ValueError("peer absent from cache and contacts")

    async def iter_dialogs(self, *, limit):
        self.dialog_reads.append(limit)
        yield SimpleNamespace(id=43, is_user=True, entity=TelegramUser(43, access_hash=1043))
        yield self.dialog

    def check_address(self, entity):
        assert entity == self.address or entity == InputPeerUser(42, 1042)

    async def get_messages(self, entity, *, ids=None, limit=None, offset_id=None):
        self.message_reads.append((entity, ids, limit))
        if entity is not None:
            self.check_address(entity)
        else:
            assert ids is not None
        return await super().get_messages(entity, ids=ids, limit=limit, offset_id=offset_id)

    async def send_message(self, entity, text, **kwargs):
        self.check_address(entity)
        return await super().send_message(entity, text, **kwargs)


@pytest.mark.parametrize("route", ["message_user", "input_peer", "recent_dialog"])
def test_first_client_reply_on_cold_entity_cache(tmp_path, monkeypatch, route):
    monkeypatch.delenv(bridge.WORK_WAKE_ENVIRONMENT, raising=False)

    async def scenario():
        config, monitor = _runtime(tmp_path)
        try:
            source = _message(100, text="First request")
            await bridge._capture_incoming_event(monitor, source)
            job = _job(monitor)
            event_id = job["event_ids"][0]
            monitor.inbox.bind_work_account(900)
            monitor.self_peer_id = 900
            client = ColdPeerClient(source)
            source.client = client
            source.chat = client.address
            if route != "message_user":
                # After capture the global message is still readable, but its
                # full sender and chat entities are gone.
                source.chat = source.sender = None
                if route == "input_peer":
                    source.input_chat = InputPeerUser(42, 1042)
            with pytest.raises(ValueError, match="absent from cache"):
                await client.get_entity(42)
            assert not client.contacts

            async def request(operation, **fields):
                return await bridge._handle_operation(
                    client, config, {"operation": operation, **fields}, inbound_monitor=monitor
                )

            incoming = await request("monitor_read", event_id=event_id)
            assert incoming["message"]["text"] == "First request"
            target = await request("monitor_target", event_id=event_id)
            assert target["target"] == {"id": 42, "kind": "private"}
            assert target["reply_to_message_id"] == 100
            page = await _read_full_history_and_confirm(client, config, monitor, job)
            assert page["target"]["id"] == 42
            assert [(row["id"], row["text"]) for row in page["messages"]] == [(100, "First request")]

            draft = {
                "peer": "42",
                "text": "First answer",
                "job_id": job["job_id"],
                "lease": job["lease"],
                "revision": job["revision"],
                "kind": "result",
                "reply_to_message_id": target["reply_to_message_id"],
            }
            dry = await request("send", **draft, mode="dry_run")
            apply = draft | {
                "mode": "apply",
                "idempotency_key": dry["idempotency_key"],
                "contract_token": dry["contract_token"],
            }
            sent = await request("send", **apply)
            replay = await request("send", **apply)
            assert sent["verified"] and replay["replayed"]
            assert client.sent == 1
            reply = client.messages[sent["message_id"]]
            assert (reply.chat_id, reply.reply_to_msg_id, reply.out, reply.message) == (42, 100, True, "First answer")
            if route == "recent_dialog":
                assert client.dialog_reads == [bridge.MAX_INBOUND_MONITOR_FALLBACK_DIALOGS] * 5
            else:
                assert client.dialog_reads == []

            # The independent verification works even when neither the
            # original message nor a dialog address can be retrieved.
            del client.messages[source.id]
            client.dialog = SimpleNamespace(id=42, is_user=True, entity=TelegramUser(43, access_hash=1043))
            client.message_reads.clear()
            proof = await _readback(client, config, monitor, job, sent["receipt_key"])
            assert proof["verified"] and proof["message_id"] == reply.id
            completed = await request(
                "job_complete_reply", job_id=job["job_id"], lease=job["lease"], receipt_key=sent["receipt_key"]
            )
            assert completed["job"]["state"] == "completed"
            assert client.message_reads == [(None, reply.id, None)] * 2
            assert client.sent == 1
        finally:
            monitor.inbox.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mismatch", "error"),
    [
        ("message_peer", "inbound_message_unavailable"),
        ("dialog_peer", "peer_not_found"),
        ("account", "inbound_account_mismatch"),
    ],
)
def test_first_client_reply_refuses_mismatched_binding(tmp_path, mismatch, error):
    async def scenario():
        config, monitor = _runtime(tmp_path)
        try:
            source = _message(100)
            monitor.record(source)
            job = _job(monitor)
            monitor.inbox.bind_work_account(900)
            monitor.self_peer_id = 900
            client = ColdPeerClient(source)
            if mismatch == "message_peer":
                source.chat_id = 43
            elif mismatch == "dialog_peer":
                source.chat = source.sender = None
                client.dialog.entity = TelegramUser(43, access_hash=1043)
            else:
                client._autostop_cached_me = TelegramUser(901, is_self=True)

            async def request(operation, **fields):
                with pytest.raises(bridge.BridgeError, match=f"^{error}$"):
                    await bridge._handle_operation(
                        client, config, {"operation": operation, **fields}, inbound_monitor=monitor
                    )

            await request("monitor_target", event_id=job["event_ids"][0])
            binding = {"job_id": job["job_id"], "lease": job["lease"], "revision": job["revision"], "peer": "42"}
            await request("read", **binding)
            await request("send", **binding, text="First answer", kind="result", reply_to_message_id=100)
            assert client.sent == 0
            assert monitor.inbox.read_job(job["job_id"])["effects"] == []
        finally:
            monitor.inbox.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("route", ["attached", "recent_dialog", "scoped_message"])
def test_grouped_history_recovers_after_latest_event_is_deleted(tmp_path, route):
    class GroupedClient(ColdPeerClient):
        async def get_messages(self, entity, **kwargs):
            result = await super().get_messages(entity, **kwargs)
            if entity is None and isinstance(kwargs.get("ids"), list):
                if route == "scoped_message":
                    return []
                if route == "attached":
                    # Telegram can omit deleted rows instead of returning None.
                    return [message for message in result if message is not None]
            return result

    async def scenario():
        config, monitor = _runtime(tmp_path)
        try:
            source, latest = _message(100, text="Still visible"), _message(101, text="Deleted")
            monitor.record(source)
            monitor.record(latest)
            job = _job(monitor)
            client = GroupedClient(source)
            if route == "attached":
                source.chat = client.address
            else:
                source.chat = source.sender = None
            # Simulate deletion after intake. Both locators remain part of the job.
            monitor.deleted([latest.id], 42)
            refreshed = await bridge._handle_operation(
                client,
                config,
                {
                    "operation": "job_refresh",
                    "job_id": job["job_id"],
                    "lease": job["lease"],
                    "expected_revision": job["revision"],
                    "event_ids": job["event_ids"],
                },
                inbound_monitor=monitor,
            )
            job = refreshed["job"]
            assert [monitor.resolve(event_id).message_id for event_id in job["event_ids"]] == [100, 101]
            page = await _read_full_history_and_confirm(client, config, monitor, job)
            assert page["target"]["id"] == 42
            assert [(row["id"], row["text"]) for row in page["messages"]] == [(100, "Still visible")]
            assert client.dialog_reads == ([] if route == "attached" else [bridge.MAX_INBOUND_MONITOR_FALLBACK_DIALOGS])

            request = {
                "operation": "send",
                "peer": "42",
                "text": "Answer",
                "job_id": job["job_id"],
                "lease": job["lease"],
                "revision": job["revision"],
                "kind": "result",
                "mode": "dry_run",
                "reply_to_message_id": latest.id,
            }
            with pytest.raises(bridge.BridgeError, match=r"^inbound_message_unavailable$"):
                await bridge._handle_operation(client, config, request, inbound_monitor=monitor)
            assert client.sent == 0
            assert monitor.inbox.read_job(job["job_id"])["effects"] == []

            request["reply_to_message_id"] = source.id
            draft = await bridge._handle_operation(client, config, request, inbound_monitor=monitor)
            sent = await bridge._handle_operation(
                client,
                config,
                request
                | {
                    "mode": "apply",
                    "contract_token": draft["contract_token"],
                    "idempotency_key": draft["idempotency_key"],
                },
                inbound_monitor=monitor,
            )
            assert sent["verified"] and client.sent == 1
            assert client.messages[sent["message_id"]].reply_to_msg_id == source.id
        finally:
            monitor.inbox.close()

    asyncio.run(scenario())


def test_grouped_history_refuses_wrong_peer_in_source_batch(tmp_path):
    async def scenario():
        config, monitor = _runtime(tmp_path)
        try:
            source, latest = _message(100), _message(101)
            monitor.record(source)
            monitor.record(latest)
            job = _job(monitor)
            wrong_peer = _message(latest.id, peer=43)

            class WrongPeerClient(ColdPeerClient):
                async def get_messages(self, entity, **kwargs):
                    if kwargs.get("ids") == [latest.id, source.id]:
                        # Telethon filters foreign messages out when given a peer.
                        return [wrong_peer if entity is None else None, source]
                    return await super().get_messages(entity, **kwargs)

            client = WrongPeerClient(source)
            with pytest.raises(bridge.BridgeError, match=r"^inbound_target_mismatch$"):
                await _read_full_history_and_confirm(client, config, monitor, job)
            assert client.dialog_reads == []
        finally:
            monitor.inbox.close()

    asyncio.run(scenario())


def test_committed_event_survives_without_wake_delivery(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    monkeypatch.setenv(bridge.WORK_WAKE_ENVIRONMENT, "/no/such/wake.sock")
    asyncio.run(bridge._capture_incoming_event(monitor, _message(100)))
    event = monitor.events()[0]
    before = monitor.generation
    asyncio.run(bridge._capture_incoming_event(monitor, _message(100)))
    assert monitor.generation == before
    monitor.inbox.close()
    reopened = TelegramInbox(config.state_dir / "inbound.sqlite3")
    assert reopened.resolve(event["event_id"]).message_id == 100
    assert reopened.status()["open_events"] == 1
    assert b"request" not in (config.state_dir / "inbound.sqlite3").read_bytes()
    reopened.close()


def test_monitor_target_rejects_completed_event_before_reading_telegram(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    monitor.inbox.result(
        job_id=job["job_id"],
        lease=job["lease"],
        expected_revision=job["revision"],
        outcome="no_reply_needed",
        event_ids=job["event_ids"],
        receipt_keys=[],
        reason_code="not_actionable",
    )

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("closed target must not read Telegram")

    monkeypatch.setattr(bridge, "_resolve_inbound_peer", unexpected)
    try:
        with pytest.raises(bridge.BridgeError, match=r"^inbound_event_not_open$"):
            asyncio.run(
                bridge._handle_operation(
                    object(),
                    config,
                    {"operation": "monitor_target", "event_id": job["event_ids"][0]},
                    inbound_monitor=monitor,
                )
            )
    finally:
        monitor.inbox.close()


def test_monitor_target_rechecks_event_after_awaited_resolution(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)

    class ClosingClient(Client):
        async def get_messages(self, entity, *, ids):
            assert entity is None and ids == 100
            monitor.inbox.result(
                job_id=job["job_id"],
                lease=job["lease"],
                expected_revision=job["revision"],
                outcome="no_reply_needed",
                event_ids=job["event_ids"],
                receipt_keys=[],
                reason_code="not_actionable",
            )
            return source

    monkeypatch.setattr(bridge, "_owner_peer_id", lambda _config: 42)
    try:
        with pytest.raises(bridge.BridgeError, match=r"^inbound_event_not_open$"):
            asyncio.run(
                bridge._handle_operation(
                    ClosingClient([source]),
                    config,
                    {"operation": "monitor_target", "event_id": job["event_ids"][0]},
                    inbound_monitor=monitor,
                )
            )
    finally:
        monitor.inbox.close()


def test_acknowledgement_keeps_event_and_voice_open(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    dry = asyncio.run(_send(client, config, monitor, job, kind="ack", text="Понял, проверю"))
    applied = asyncio.run(_send(client, config, monitor, job, kind="ack", text="Понял, проверю", mode="apply", dry=dry))
    assert applied["monitor_event_closed"] is False
    ref = monitor.require_open(job["event_ids"][0])
    monitor.reserve_voice_stage(ref)
    with pytest.raises(InboxError, match="inbox_result_receipt_required"):
        monitor.inbox.result(
            job_id=job["job_id"],
            lease=job["lease"],
            expected_revision=job["revision"],
            outcome="answered",
            event_ids=job["event_ids"],
            receipt_keys=[applied["receipt_key"]],
        )
    monitor.inbox.close()


def test_exact_result_receipt_finishes_all_covered_events(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Готово"))
    applied = asyncio.run(_send(client, config, monitor, job, kind="result", text="Готово", mode="apply", dry=dry))
    result = asyncio.run(
        bridge._handle_job_operation(
            client,
            config,
            {
                "operation": "job_result",
                "job_id": job["job_id"],
                "lease": job["lease"],
                "expected_revision": job["revision"],
                "outcome": "answered",
                "event_ids": job["event_ids"],
                "receipt_keys": [applied["receipt_key"]],
            },
            monitor,
        )
    )
    assert result["job"]["state"] == "completed"
    assert monitor.status()["open_events"] == 0
    assert client.sent == 1
    monitor.inbox.close()


def test_client_send_cannot_forge_handoff_receipt(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    with pytest.raises(bridge.BridgeError, match="job_handoff_required"):
        asyncio.run(_send(client, config, monitor, job, kind="handoff", text="A human will handle it"))
    assert client.sent == 0
    assert monitor.inbox.read_job(job["job_id"])["effects"] == []
    with pytest.raises(InboxError, match="inbox_result_receipt_required"):
        monitor.inbox.result(
            job_id=job["job_id"],
            lease=job["lease"],
            expected_revision=job["revision"],
            outcome="handoff",
            event_ids=job["event_ids"],
            receipt_keys=[],
        )
    assert monitor.status()["open_events"] == 1
    monitor.inbox.close()


@pytest.mark.parametrize("mismatch", ["client_reply", "wrong_owner", "wrong_digest"])
def test_old_verified_handoff_effect_requires_exact_native_owner_ledger(tmp_path, monkeypatch, mismatch):
    config, monitor = _runtime(tmp_path)
    monitor.record(_message(100))
    job = _job(monitor)
    asyncio.run(_read_full_history_and_confirm(Client([_message(100)]), config, monitor, job))
    digest = hashlib.sha256(b"Synthetic handoff").hexdigest()
    effect_key = monitor.inbox.reserve_effect(
        job_id=job["job_id"],
        lease=job["lease"],
        expected_revision=job["revision"],
        kind="handoff",
        text_sha256=digest,
        peer_id=42,
        reply_to_message_id=100,
    )
    monitor.inbox.verify_effect(effect_key=effect_key, receipt_key=effect_key, message_id=101)
    monkeypatch.setattr(bridge, "_owner_peer_id", lambda *_args, **_kwargs: 84)
    key = bridge._ensure_private_key(config.state_dir / "contract.key")
    delivered_peer = 85 if mismatch == "wrong_owner" else 84
    binding = hmac.new(key, f"owner\0{delivered_peer}".encode(), hashlib.sha256).digest()
    entry = {
        "operation": "send_owner_notification",
        "target_role": "owner",
        "target_fingerprint": f"{int.from_bytes(binding[:8], 'big') or 1:016x}",
        "message_id": 101,
        "text_sha256": digest,
        "readback_verified": True,
    }
    if mismatch == "client_reply":
        entry.update(operation="send_text", peer_id=42, reply_to_message_id=100)
    elif mismatch == "wrong_digest":
        entry["text_sha256"] = hashlib.sha256(b"A different handoff").hexdigest()
    bridge._save_idempotency(config.state_dir / "idempotency.json", {effect_key: entry})
    request = {
        "operation": "job_result",
        "job_id": job["job_id"],
        "lease": job["lease"],
        "expected_revision": job["revision"],
        "outcome": "handoff",
        "event_ids": job["event_ids"],
        "receipt_keys": [effect_key],
    }
    with pytest.raises(bridge.BridgeError, match="job_handoff_receipt_required"):
        asyncio.run(bridge._handle_operation(object(), config, request, inbound_monitor=monitor))
    assert monitor.inbox.read_job(job["job_id"])["state"] == "running"
    assert monitor.inbox.event_state(job["event_ids"][0]) == "open"
    monitor.inbox.close()


def _media_request(config, operation):
    outbox = config.socket_path.parent / "outbox"
    outbox.mkdir(mode=0o700)
    suffix = ".pdf" if operation == "send_document" else ".jpg"
    path = outbox / ("synthetic" + suffix)
    path.write_bytes(_minimal_pdf() if suffix == ".pdf" else b"\xff\xd8synthetic\xff\xd9")
    path.chmod(0o600)
    return {
        "operation": operation,
        "peer": "42",
        "document" if suffix == ".pdf" else "photo": str(path),
        "caption": "Synthetic attachment",
        "mode": "dry_run",
    }


def test_raw_markdown_text_keeps_verified_job_receipt(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = MarkdownDefaultClient([source])
    text = "  **literal** _text_\n "
    assert MarkdownDefaultClient.rendered(text, {}) != text
    dry = asyncio.run(_send(client, config, monitor, job, kind="result", text=text))
    sent = asyncio.run(_send(client, config, monitor, job, kind="result", text=text, mode="apply", dry=dry))
    assert sent["verified"] is True and client.messages[sent["message_id"]].message == text
    effect = monitor.inbox.read_job(job["job_id"])["effects"][0]
    assert effect["verified"] == 1 and effect["effect_key"] == sent["receipt_key"]
    monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send_photo", "send_document"])
@pytest.mark.parametrize("isolated", [True, False])
def test_raw_markdown_caption_keeps_verified_job_media_receipt(tmp_path, monkeypatch, operation, isolated):
    from dataclasses import replace

    config, monitor = _runtime(tmp_path)
    if isolated:
        config = replace(config, client_uid=10001)
        store_id = monitor.inbox.import_transport_receipts({})
        bridge._save_idempotency(config.state_dir / "idempotency.json", ["transport_receipts_v1", store_id])
        config = bridge._select_receipts(config, monitor.inbox)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = MarkdownDefaultClient([source])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    caption = "  **literal** _caption_\n "
    request = _media_request(config, operation) | {
        "caption": caption,
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
        "kind": "result",
        "reply_to_message_id": 100,
    }
    if isolated:
        bridge._authorize_client_request(request, monitor)
        with pytest.raises(bridge.BridgeError, match="path_invalid"):
            asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
        field = operation.removeprefix("send_")
        shared = Path(request[field])
        scoped = shared.parent / job["job_id"]
        scoped.mkdir(mode=0o700)
        request[field] = str(shared.rename(scoped / shared.name))
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    sent = asyncio.run(
        bridge._handle_operation(
            client,
            config,
            request
            | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": dry["idempotency_key"]},
            inbound_monitor=monitor,
        )
    )
    assert sent["verified"] is True and client.messages[sent["message_id"]].message == caption
    assert monitor.inbox.read_job(job["job_id"])["effects"][0]["verified"] == 1
    monitor.inbox.close()


def test_raw_markdown_owner_notification_keeps_verified_native_receipt(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    client = MarkdownDefaultClient([])
    monkeypatch.setattr(bridge, "_owner_peer_id", lambda *_args, **_kwargs: 84)

    async def owner(_client, _config):
        return 84, {"id": 84, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_owner_target", owner)
    text = "  **literal** _owner_\n "
    request = {
        "operation": "notify_owner",
        "kind": "completion",
        "notification_key": "raw-owner",
        "text": text,
        "mode": "dry_run",
    }
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    sent = asyncio.run(
        bridge._handle_operation(
            client,
            config,
            request | {"mode": "apply", "contract_token": dry["contract_token"]},
            inbound_monitor=monitor,
        )
    )
    assert sent["verified"] is True and client.messages[sent["message_id"]].message == text
    assert (
        next(iter(bridge._load_idempotency(config.state_dir / "idempotency.json").values()))["readback_verified"]
        is True
    )
    monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send_photo", "send_document"])
@pytest.mark.parametrize("enabled", [True, False])
def test_direct_owner_media_without_inbound_job_preserves_send_policy(tmp_path, monkeypatch, operation, enabled):
    config, monitor = _runtime(tmp_path)
    if not enabled:
        monitor.inbox.duty_set(False)
        monitor.capture_enabled = False
    client = MediaClient([_message(100, out=True)])

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    request = _media_request(config, operation)
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    apply = request | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": "owner-media"}
    sent = asyncio.run(bridge._handle_operation(client, config, apply, inbound_monitor=monitor))
    repeated = asyncio.run(bridge._handle_operation(client, config, apply, inbound_monitor=monitor))
    assert sent["verified"] and repeated["replayed"] and client.sent == 1
    assert "receipt_key" not in sent and monitor.inbox.active_jobs() == []
    assert monitor.status()["open_events"] == 0
    with pytest.raises(bridge.BridgeError, match="job_binding_required"):
        asyncio.run(
            bridge._handle_operation(client, config, request | {"reply_to_message_id": 100}, inbound_monitor=monitor)
        )
    monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send_photo", "send_document"])
@pytest.mark.parametrize(
    ("change", "error"),
    [("source", "contract_reply_source_changed"), ("reply_target", "contract_reply_target_changed")],
)
def test_job_media_contract_binds_reply_source(tmp_path, monkeypatch, operation, change, error):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    second = _message(101)
    monitor.record(source)
    monitor.record(second)
    job = _job(monitor)
    client = MediaClient([source, second])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    request = _media_request(config, operation) | {
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
        "kind": "result",
        "reply_to_message_id": 100,
    }

    def call(payload):
        return asyncio.run(bridge._handle_operation(client, config, payload, inbound_monitor=monitor))

    dry = call(request)
    if change == "source":
        source.message = "Edited request after dry-run"
        key = dry["idempotency_key"]
    else:
        request |= {"reply_to_message_id": 101, "effect_slot": 1}
        key = call(request)["idempotency_key"]
    with pytest.raises(bridge.BridgeError, match=error):
        call(request | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": key})
    assert client.sent == 0
    assert not (config.state_dir / "idempotency.json").exists()
    assert all(
        not effect["attempted"] and not effect["verified"]
        for effect in monitor.inbox.read_job(job["job_id"])["effects"]
    )

    if change == "source":
        with pytest.raises(InboxError, match=r"^inbox_context_stale$"):
            call(request)
        read = call({"operation": "monitor_read", "event_id": job["event_ids"][0]})
        assert read["message"]["text"] == source.message
        job = call(
            {
                "operation": "job_refresh",
                "job_id": job["job_id"],
                "lease": job["lease"],
                "expected_revision": job["revision"],
                "event_ids": job["event_ids"],
            }
        )["job"]
        request |= {"revision": job["revision"]}
        asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))
    refreshed = call(request)
    apply = request | {
        "mode": "apply",
        "contract_token": refreshed["contract_token"],
        "idempotency_key": refreshed["idempotency_key"],
    }
    sent = call(apply)
    replay = call(apply)
    assert sent["verified"] and replay["replayed"] and client.sent == 1
    assert client.messages[sent["message_id"]].reply_to_msg_id == request["reply_to_message_id"]
    assert monitor.inbox.read_effect(refreshed["idempotency_key"])["verified"] == 1
    ledger_path = config.state_dir / "idempotency.json"
    ledger_before = ledger_path.read_bytes()
    client.messages[request["reply_to_message_id"]].message = "Edited again after verified send"
    with pytest.raises(InboxError, match=r"^inbox_context_stale$"):
        call(request)
    proof = call(
        {
            "operation": "job_effect_readback",
            "job_id": job["job_id"],
            "lease": job["lease"],
            "expected_revision": job["revision"],
            "effect_key": sent["receipt_key"],
        }
    )
    assert proof["verified"] is True and proof["receipt_key"] == sent["receipt_key"]
    assert client.sent == 1 and ledger_path.read_bytes() == ledger_before
    monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send_photo", "send_document"])
def test_job_media_verifies_result_but_cannot_forge_handoff(tmp_path, monkeypatch, operation):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = MediaClient([source])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    request = _media_request(config, operation) | {
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
        "kind": "handoff",
        "reply_to_message_id": 100,
    }
    with pytest.raises(bridge.BridgeError, match="job_handoff_required"):
        asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    assert client.sent == 0 and monitor.inbox.read_job(job["job_id"])["effects"] == []
    request["kind"] = "result"
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    apply = request | {
        "mode": "apply",
        "contract_token": dry["contract_token"],
        "idempotency_key": dry["idempotency_key"],
    }
    sent = asyncio.run(bridge._handle_operation(client, config, apply, inbound_monitor=monitor))
    replay = asyncio.run(bridge._handle_operation(client, config, apply, inbound_monitor=monitor))
    assert sent["receipt_key"] == replay["receipt_key"] and client.sent == 1
    completed = monitor.inbox.result(
        job_id=job["job_id"],
        lease=job["lease"],
        expected_revision=job["revision"],
        outcome="answered",
        event_ids=job["event_ids"],
        receipt_keys=[sent["receipt_key"]],
    )
    assert completed["state"] == "completed" and monitor.status()["open_events"] == 0
    monitor.inbox.close()


def test_incoming_present_before_dryrun_refuses_stale_answer(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source, _message(101, text="Actually four")])
    with pytest.raises(InboxError, match="inbox_context_stale"):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Two items"))
    assert client.sent == 0
    assert monitor.status()["open_events"] == 2
    monitor.inbox.close()


def test_lost_send_result_blocks_new_slot_and_keeps_original_key(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready"))
    client.fail_send = True
    with pytest.raises(OSError):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    with pytest.raises(InboxError, match="inbox_effect_outcome_unknown"):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Another attempt", slot=1))
    with pytest.raises(bridge.BridgeError, match="send_outcome_uncertain"):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    assert client.sent == 1
    assert monitor.require_open(job["event_ids"][0])
    monitor.inbox.close()


def test_prepared_answer_can_be_replaced_after_context_refresh(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    old_dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Two items"))
    new_source = _message(101, text="Four items")
    client.messages[101] = new_source
    new_id = monitor.record(new_source)
    job = monitor.inbox.refresh_job(
        job_id=job["job_id"],
        lease=job["lease"],
        expected_revision=job["revision"],
        event_ids=[*job["event_ids"], new_id],
    )
    new_dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Four items"))
    assert new_dry["idempotency_key"] != old_dry["idempotency_key"]
    applied = asyncio.run(
        _send(client, config, monitor, job, kind="result", text="Four items", mode="apply", dry=new_dry)
    )
    finished = monitor.inbox.result(
        job_id=job["job_id"],
        lease=job["lease"],
        expected_revision=job["revision"],
        outcome="answered",
        event_ids=job["event_ids"],
        receipt_keys=[applied["receipt_key"]],
    )
    assert finished["state"] == "completed"
    assert client.sent == 1
    monitor.inbox.close()


def test_missing_ledger_cannot_replay_attempted_effect(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready"))
    client.fail_send = True
    with pytest.raises(OSError):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    (config.state_dir / "idempotency.json").unlink()
    client.fail_send = False
    with pytest.raises(bridge.BridgeError, match="send_outcome_uncertain"):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    assert client.sent == 1
    current = monitor.inbox.read_job(job["job_id"])
    assert current["state"] == "needs_review"
    assert current["reason_code"] == "send_ledger_unavailable"
    monitor.inbox.close()


@pytest.mark.parametrize("needs_review", [False, True])
def test_effect_readback_known_id_handles_new_context_without_finishing(tmp_path, needs_review):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = ReadbackClient([source])
    dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready"))
    client.fail_readback = True
    with pytest.raises(OSError):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    new_message = _message(102, text="A new clarification")
    client.messages[102] = new_message
    monitor.record(new_message)
    with pytest.raises(InboxError, match="inbox_context_stale"):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    if needs_review:
        job = monitor.inbox.needs_review(
            job_id=job["job_id"],
            lease=job["lease"],
            expected_revision=job["revision"],
            reason_code="send_outcome_uncertain",
        )
    client.fail_readback = False
    client.reads.clear()
    proof = asyncio.run(_readback(client, config, monitor, job, dry["idempotency_key"]))
    repeated = asyncio.run(_readback(client, config, monitor, job, dry["idempotency_key"]))
    assert proof["verified"] and repeated["replayed"]
    assert proof["receipt_key"] == dry["idempotency_key"] and proof["message_id"] == 101
    assert client.reads == [(None, 101), (None, 101)] and client.sent == 1
    current = monitor.inbox.read_job(job["job_id"])
    assert current["revision"] == job["revision"] and current["context_revision"] == job["context_revision"]
    assert current["state"] == job["state"] and current["event_ids"] == job["event_ids"]
    assert current["effects"][0]["verified"] == 1
    ledger = bridge._load_idempotency(config.state_dir / "idempotency.json")[proof["receipt_key"]]
    assert ledger["message_id"] == 101 and ledger["readback_verified"] is True
    with pytest.raises(InboxError, match="inbox_context_stale"):
        monitor.inbox.result(
            job_id=job["job_id"],
            lease=job["lease"],
            expected_revision=job["revision"],
            outcome="answered",
            event_ids=job["event_ids"],
            receipt_keys=[proof["receipt_key"]],
        )
    assert monitor.status()["open_events"] == 2
    with pytest.raises(bridge.BridgeError, match="job_effect_message_id_conflict"):
        asyncio.run(
            _readback(client, config, monitor, job, proof["receipt_key"], message_id=102, effects_reviewed=True)
        )
    monitor.inbox.close()


def _unknown_text_effect(tmp_path):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = ReadbackClient([source])
    dry = asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready"))
    client.lose_text_response = True
    with pytest.raises(OSError):
        asyncio.run(_send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry))
    client.reads.clear()
    return config, monitor, job, client, dry["idempotency_key"]


@pytest.mark.parametrize("mismatch", ["peer", "body", "reply", "incoming", "id"])
def test_unknown_effect_manual_readback_rejects_wrong_exact_message(tmp_path, mismatch):
    config, monitor, job, client, key = _unknown_text_effect(tmp_path)
    message = client.messages[101]
    if mismatch == "peer":
        message.chat_id = 43
    elif mismatch == "body":
        message.message = "An unrelated answer"
    elif mismatch == "reply":
        message.reply_to_msg_id = 99
    elif mismatch == "incoming":
        message.out = False
    else:
        message.id = 102
    with pytest.raises(bridge.BridgeError, match="job_effect_readback_failed"):
        asyncio.run(_readback(client, config, monitor, job, key, message_id=101, effects_reviewed=True))
    assert monitor.inbox.read_effect(key)["verified"] == 0 and client.sent == 1
    assert bridge._load_idempotency(config.state_dir / "idempotency.json")[key]["message_id"] == 0
    monitor.inbox.close()


def test_unknown_effect_manual_id_requires_review_and_never_resends(tmp_path):
    config, monitor, job, client, key = _unknown_text_effect(tmp_path)
    with pytest.raises(bridge.BridgeError, match="job_effect_message_id_required"):
        asyncio.run(_readback(client, config, monitor, job, key))
    with pytest.raises(bridge.BridgeError, match="job_effect_manual_review_required"):
        asyncio.run(_readback(client, config, monitor, job, key, message_id=101))
    with pytest.raises(bridge.BridgeError, match="job_effect_message_id_invalid"):
        asyncio.run(_readback(client, config, monitor, job, key, message_id=True, effects_reviewed=True))
    assert client.reads == []
    proof = asyncio.run(_readback(client, config, monitor, job, key, message_id=101, effects_reviewed=True))
    assert proof["verified"] and proof["receipt_key"] == key and client.sent == 1
    assert client.reads == [(None, 101)] and monitor.status()["open_events"] == 1
    monitor.inbox.close()


@pytest.mark.parametrize("mismatch", ["missing", "operation", "peer", "reply", "digest"])
def test_effect_readback_requires_original_consistent_native_ledger(tmp_path, mismatch):
    config, monitor, job, client, key = _unknown_text_effect(tmp_path)
    path = config.state_dir / "idempotency.json"
    ledger = bridge._load_idempotency(path)
    expected = "job_effect_ledger_conflict"
    if mismatch == "missing":
        path.unlink()
        expected = "job_effect_ledger_required"
    else:
        changes = {
            "operation": ("operation", "send_owner_notification"),
            "peer": ("peer_id", 43),
            "reply": ("reply_to_message_id", 99),
            "digest": ("text_sha256", "0" * 64),
        }
        field, value = changes[mismatch]
        ledger[key][field] = value
        bridge._save_idempotency(path, ledger)
    with pytest.raises(bridge.BridgeError, match=expected):
        asyncio.run(_readback(client, config, monitor, job, key, message_id=101, effects_reviewed=True))
    assert client.reads == [] and client.sent == 1
    assert monitor.inbox.read_effect(key)["verified"] == 0
    monitor.inbox.close()


def test_effect_readback_requires_current_exact_job_binding(tmp_path):
    config, monitor, job, client, key = _unknown_text_effect(tmp_path)
    with pytest.raises(InboxError, match="inbox_lease_mismatch"):
        asyncio.run(_readback(client, config, monitor, job | {"lease": "wrong-lease"}, key, message_id=101))
    with pytest.raises(InboxError, match="inbox_revision_conflict"):
        asyncio.run(_readback(client, config, monitor, job | {"revision": job["revision"] - 1}, key, message_id=101))
    assert client.reads == [] and monitor.inbox.read_effect(key)["verified"] == 0
    monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send_photo", "send_document"])
@pytest.mark.parametrize("known", [True, False])
def test_media_effect_readback_uses_native_intent_and_exact_receipt(tmp_path, monkeypatch, operation, known):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = ReadbackClient([source])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    request = _media_request(config, operation) | {
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
        "kind": "result",
        "reply_to_message_id": 100,
    }
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    client.fail_readback = known
    client.lose_file_response = not known
    apply = request | {
        "mode": "apply",
        "contract_token": dry["contract_token"],
        "idempotency_key": dry["idempotency_key"],
    }
    with pytest.raises(OSError):
        asyncio.run(bridge._handle_operation(client, config, apply, inbound_monitor=monitor))
    for path in (config.socket_path.parent / "outbox").iterdir():
        path.unlink()
    client.fail_readback = False
    if operation == "send_photo" and known:
        client.messages[101].synthetic_content = b"Telegram transformed image"
    if known:
        # Pre-fix media intents have no source digest; exact readback still recovers them.
        path = config.state_dir / "idempotency.json"
        ledger = bridge._load_idempotency(path)
        del ledger[dry["idempotency_key"]]["reply_message_sha256"]
        bridge._save_idempotency(path, ledger)
    params = {} if known else {"message_id": 101, "effects_reviewed": True}
    proof = asyncio.run(_readback(client, config, monitor, job, dry["idempotency_key"], **params))
    assert proof["verified"] and proof["receipt_key"] == dry["idempotency_key"] and client.sent == 1
    assert client.downloads == (0 if operation == "send_photo" and known else 1)
    assert monitor.status()["open_events"] == 1 and monitor.inbox.read_job(job["job_id"])["state"] == "running"
    monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send_photo", "send_document"])
def test_unknown_media_effect_rejects_content_with_matching_metadata(tmp_path, monkeypatch, operation):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = ReadbackClient([source])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    request = _media_request(config, operation) | {
        "job_id": job["job_id"],
        "lease": job["lease"],
        "revision": job["revision"],
        "kind": "result",
        "reply_to_message_id": 100,
    }
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    client.lose_file_response = True
    with pytest.raises(OSError):
        asyncio.run(
            bridge._handle_operation(
                client,
                config,
                request
                | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": dry["idempotency_key"]},
                inbound_monitor=monitor,
            )
        )
    original = client.messages[101].synthetic_content
    client.messages[101].synthetic_content = b"X" + original[1:]
    with pytest.raises(bridge.BridgeError, match="job_effect_readback_failed"):
        asyncio.run(
            _readback(client, config, monitor, job, dry["idempotency_key"], message_id=101, effects_reviewed=True)
        )
    assert monitor.inbox.read_effect(dry["idempotency_key"])["verified"] == 0 and client.sent == 1
    monitor.inbox.close()


def test_unknown_handoff_cannot_claim_another_identical_owner_message(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = Client([source])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))
    monkeypatch.setattr(bridge, "_owner_peer_id", lambda *_args, **_kwargs: 84)

    async def resolve(_client, peer):
        return int(peer), {"id": int(peer), "kind": "private"}

    async def owner(_client, _config):
        return 84, {"id": 84, "kind": "private"}

    async def history(entity, *, limit):
        for message in sorted(client.messages.values(), key=lambda item: item.id, reverse=True)[:limit]:
            if message.chat_id == entity:
                yield message

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    monkeypatch.setattr(bridge, "_resolve_owner_target", owner)
    monkeypatch.setattr(client, "iter_messages", history)
    request = {
        "operation": "job_handoff",
        "job_id": job["job_id"],
        "lease": job["lease"],
        "expected_revision": job["revision"],
        "reply_to_message_id": 100,
        "text": "Synthetic human handoff",
        "mode": "dry_run",
    }

    def call(payload):
        return asyncio.run(bridge._handle_operation(client, config, payload, inbound_monitor=monitor))

    try:
        dry = call(request)
        key = dry["idempotency_key"]
        apply = request | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": key}
        client.fail_send = True
        with pytest.raises(OSError):
            call(apply)
        client.fail_send = False
        # An independent human outgoing with identical text is not evidence
        # that the unknown agent handoff succeeded. A second agent send to
        # this peer is itself forbidden until the original outcome is known.
        human_outgoing = asyncio.run(client.send_message(84, request["text"]))
        human_outgoing.sender_id = 900
        before = (config.state_dir / "idempotency.json").read_bytes()
        for retry in (request, apply):
            with pytest.raises(bridge.BridgeError, match="owner_notification_outcome_uncertain"):
                call(retry)
        assert client.sent == 2
        assert (config.state_dir / "idempotency.json").read_bytes() == before
        effect = monitor.inbox.read_effect(key)
        assert effect["attempted"] == 1 and effect["verified"] == 0 and effect["receipt_key"] is None
        with pytest.raises(InboxError, match="inbox_receipt_unverified"):
            call(
                request
                | {
                    "operation": "job_result",
                    "outcome": "handoff",
                    "event_ids": job["event_ids"],
                    "receipt_keys": [key],
                }
            )
        assert monitor.inbox.read_job(job["job_id"])["state"] == "running" and monitor.status()["open_events"] == 1
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("known", [True, False])
def test_handoff_effect_readback_requires_current_owner_and_exact_message(tmp_path, monkeypatch, known):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    client = ReadbackClient([source])
    asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))
    owner_id = 84
    monkeypatch.setattr(bridge, "_owner_peer_id", lambda *_args, **_kwargs: owner_id)

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    async def owner(_client, _config):
        return owner_id, {"id": owner_id, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)
    monkeypatch.setattr(bridge, "_resolve_owner_target", owner)
    request = {
        "operation": "job_handoff",
        "job_id": job["job_id"],
        "lease": job["lease"],
        "expected_revision": job["revision"],
        "reply_to_message_id": 100,
        "text": "Synthetic human handoff",
        "mode": "dry_run",
    }
    dry = asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))
    client.fail_readback = known
    client.lose_text_response = not known
    with pytest.raises(OSError):
        asyncio.run(
            bridge._handle_operation(
                client,
                config,
                request
                | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": dry["idempotency_key"]},
                inbound_monitor=monitor,
            )
        )
    client.fail_readback = False
    client.lose_text_response = False
    client.reads.clear()
    owner_id = 85
    with pytest.raises(bridge.BridgeError, match="job_effect_ledger_conflict"):
        asyncio.run(_readback(client, config, monitor, job, dry["idempotency_key"]))
    assert client.reads == []
    owner_id = 84
    params = {} if known else {"message_id": 101, "effects_reviewed": True}
    proof = asyncio.run(_readback(client, config, monitor, job, dry["idempotency_key"], **params))
    assert proof["verified"] and proof["message_id"] == 101 and client.sent == 1
    assert client.messages[101].chat_id == 84 and monitor.status()["open_events"] == 1
    monitor.inbox.close()


def test_job_effect_readback_cli_preserves_exact_manual_receipt_arguments():
    args = bridge.build_parser().parse_args(
        [
            "--account",
            "work",
            "job-effect-readback",
            "--job-id",
            "job-" + "a" * 32,
            "--lease",
            "exact-lease",
            "--expected-revision",
            "4",
            "--effect-key",
            "tgjob-" + "b" * 64,
            "--message-id",
            "101",
            "--effects-reviewed",
        ]
    )
    request = bridge._job_cli_request(args)
    assert request["operation"] == "job_effect_readback"
    assert request["effect_key"] == "tgjob-" + "b" * 64
    assert request["expected_revision"] == 4 and request["message_id"] == 101 and request["effects_reviewed"] is True


def test_history_respects_enabled_windows_and_off_messages(tmp_path):
    _config, monitor = _runtime(tmp_path)
    now = datetime.now(UTC)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    monitor.inbox.duty_set(True, at=(now - timedelta(minutes=10)).isoformat())
    client = Client(
        [
            _message(90, at=now - timedelta(hours=2)),
            _message(100, at=now - timedelta(minutes=45)),
            _message(101, at=now - timedelta(minutes=20)),
            _message(102, at=now - timedelta(minutes=5)),
            _message(103, out=True),
        ]
    )
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert [monitor.resolve(row["event_id"]).message_id for row in monitor.events()] == [100, 102]
    assert monitor.inbox.checkpoint(42) == 103
    assert monitor.inbox.health()["intake"]["state"] == "ready"
    monitor.inbox.close()


@pytest.mark.parametrize("case", ["outgoing", "outside_duty", "nonprivate", "incoming"])
def test_unrelated_history_row_cannot_clear_a_gap_or_change_another_chat(tmp_path, case):
    _, monitor = _runtime(tmp_path)
    monitor.self_peer_id = 900
    inbox = monitor.inbox
    now = datetime.now(UTC)
    expected = _message(100, at=now)
    other = _message(
        100,
        peer=42 if case == "nonprivate" else 43,
        out=case in {"outgoing", "nonprivate"},
        at=now - timedelta(hours=2) if case == "outside_duty" else now,
    )
    if case == "nonprivate":
        other.is_private = False

    class MixedHistory(Client):
        async def iter_messages(self, entity, **kwargs):
            yield other

    try:
        inbox.advance_checkpoint(42, 99)
        inbox.mark_gap(peer_id=42, message_id=100, received_at=now.isoformat(), reason_code="capacity")
        gap = inbox.gaps()
        with pytest.raises(bridge.BridgeError, match="history_peer_invalid"):
            asyncio.run(bridge._reconcile_incoming_history(MixedHistory([expected]), monitor))
        assert inbox.checkpoint(42) == 99 and inbox.gaps() == gap
        assert not inbox.outgoing_context(43) and not inbox.outgoing_context(42)
        assert not monitor.events()

        asyncio.run(bridge._reconcile_incoming_history(Client([expected]), monitor))
        assert inbox.checkpoint(42) == 100 and not inbox.gaps()
        assert [monitor.resolve(row["event_id"]).message_id for row in monitor.events()] == [100]
    finally:
        inbox.close()


@pytest.mark.parametrize("tip_deleted", [False, True])
@pytest.mark.parametrize("jumps_past_tip", [False, True])
def test_short_private_history_cannot_certify_observed_dialog_tip(tmp_path, tip_deleted, jumps_past_tip):
    _config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True
    now = datetime.now(UTC)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    monitor.inbox.duty_set(True, at=(now - timedelta(minutes=10)).isoformat())
    prefix = _message(100, at=now - timedelta(minutes=50))
    tip = _message(105, at=now - timedelta(minutes=45))

    class IncompleteHistoryClient(Client):
        saw_tip = False
        scans = 0

        async def iter_messages(self, entity, **kwargs):
            self.scans += 1
            async for message in super().iter_messages(entity, **kwargs):
                if self.saw_tip or message.id != tip.id:
                    yield message
            if jumps_past_tip and not self.saw_tip and tip.id in self.messages:
                yield _message(106, at=tip.date)

    client = IncompleteHistoryClient([prefix, tip])

    def assert_uncovered():
        assert monitor.inbox.checkpoint(42) == prefix.id
        assert monitor.inbox.status()["open_events"] == 1
        assert any(window["closed_at"] for window in monitor.inbox.recovery_windows())
        assert monitor.inbox.health()["intake"] == {"state": "held", "error_code": "history_reconciliation_changed"}

    async def scenario():
        await bridge._reconcile_incoming_history(client, monitor)
        assert_uncovered()
        assert monitor.reconcile_requested.is_set()
        monitor.reconcile_requested.clear()

        if tip_deleted:
            client.messages.pop(tip.id)
            client.update_revision += 1
        else:
            await bridge._reconcile_incoming_history(client, monitor)
            assert_uncovered()
            assert monitor.reconciliation_stopped and not monitor.reconcile_requested.is_set()
            await bridge._reconcile_incoming_history(client, monitor)
            assert client.scans == 2
            client.saw_tip = True
            monitor.note_reconciliation_update(tip)
            assert monitor.reconcile_requested.is_set()
            monitor.reconcile_requested.clear()

        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.intake_reconciliation() == "complete"
        assert all(window["closed_at"] is None for window in monitor.inbox.recovery_windows())
        expected = prefix.id if tip_deleted else tip.id
        assert monitor.inbox.checkpoint(42) == expected
        expected_events = [prefix.id] if tip_deleted else [prefix.id, tip.id]
        assert [monitor.resolve(row["event_id"]).message_id for row in monitor.events()] == expected_events
        assert monitor.inbox.status()["gap_count"] == 0
        assert client.sent == 0

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize(
    ("reason", "intake_error", "opening_second"),
    [
        ("capacity", "inbound_monitor_full", False),
        ("capacity", "inbound_monitor_full", True),
        ("inbound_capture_failed", "inbound_capture_failed", False),
    ],
)
def test_missing_peer_keeps_admission_gap_and_original_incident_open(tmp_path, reason, intake_error, opening_second):
    _config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True
    now = datetime.now(UTC)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    opened_at = (now - timedelta(minutes=10)).replace(microsecond=500000)
    monitor.inbox.duty_set(True, at=opened_at.isoformat())
    received_at = opened_at.replace(microsecond=0) if opening_second else now - timedelta(minutes=45)
    message = _message(100, at=received_at)
    monitor.inbox.mark_gap(peer_id=42, message_id=message.id, received_at=message.date.isoformat(), reason_code=reason)
    monitor.inbox.set_health("intake", "held", intake_error)
    opening = monitor.inbox.pending_notifications()[0]
    monitor.inbox.notification_verified(opening["notification_id"], "verified-opening")
    client = Client([])

    async def scenario():
        for retry in (True, False):
            await bridge._reconcile_incoming_history(client, monitor)
            assert monitor.inbox.health()["intake"] == {"state": "held", "error_code": intake_error}
            assert monitor.inbox.status()["gap_count"] == 1
            assert any(window["closed_at"] for window in monitor.inbox.recovery_windows())
            assert not monitor.inbox.pending_notifications()
            assert monitor.reconcile_requested.is_set() is retry
            monitor.reconcile_requested.clear()
        assert monitor.reconciliation_stopped
        client.messages[message.id] = message
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.inbox.events() == []

        monitor.note_reconciliation_update(message)
        assert monitor.reconcile_requested.is_set()
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.intake_reconciliation() == "complete"
        assert monitor.inbox.status()["gap_count"] == 0
        assert monitor.inbox.checkpoint(42) == message.id
        assert all(window["closed_at"] is None for window in monitor.inbox.recovery_windows())
        recovery = monitor.inbox.pending_notifications()
        assert [(row["kind"], row["incident_id"]) for row in recovery] == [("recovery", opening["incident_id"])]
        assert client.sent == 0

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("unrelated", ["covered", "off_duty", "recovered_window", "review_only"])
def test_unrelated_gap_does_not_block_completed_reconciliation(tmp_path, unrelated):
    _config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True
    now = datetime.now(UTC)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    monitor.inbox.duty_set(True, at=(now - timedelta(minutes=10)).isoformat())
    when = now - timedelta(minutes=20 if unrelated == "off_duty" else 45)
    reason = "boundary_instruction_unavailable" if unrelated == "review_only" else "capacity"
    if unrelated == "covered":
        monitor.inbox.advance_checkpoint(42, 100)
    if unrelated == "recovered_window":
        monitor.inbox.mark_window_recovered(monitor.inbox.recovery_windows()[0]["window_id"])
    monitor.inbox.mark_gap(peer_id=42, message_id=100, received_at=when.isoformat(), reason_code=reason)

    try:
        asyncio.run(bridge._reconcile_incoming_history(Client([]), monitor))
        assert monitor.intake_reconciliation() == "complete"
        assert monitor.inbox.status()["gap_count"] == 1
        assert all(window["closed_at"] is None for window in monitor.inbox.recovery_windows())
        assert not monitor.reconcile_requested.is_set()
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("checkpoint_current", [False, True])
def test_retention_keeps_answered_input_deduplicated_before_startup_catchup(tmp_path, checkpoint_current):
    config, first = _runtime(tmp_path)
    source = _message(100)
    client = Client([source])
    try:
        asyncio.run(bridge._capture_incoming_event(first, source))
        job = _job(first)
        old_event_id = job["event_ids"][0]
        dry = asyncio.run(_send(client, config, first, job, kind="result", text="Synthetic result."))
        proof = asyncio.run(
            _send(client, config, first, job, kind="result", text="Synthetic result.", mode="apply", dry=dry)
        )
        result = asyncio.run(
            bridge._handle_job_operation(
                client,
                config,
                {
                    "operation": "job_result",
                    "job_id": job["job_id"],
                    "lease": job["lease"],
                    "expected_revision": job["revision"],
                    "outcome": "answered",
                    "event_ids": job["event_ids"],
                    "receipt_keys": [proof["receipt_key"]],
                },
                first,
            )
        )
        assert result["job"]["state"] == "completed" and first.reconcile_requested.is_set()
        first.inbox.finish_execution(
            job_id=job["job_id"],
            lease=job["lease"],
            expected_revision=result["job"]["revision"],
            proof_kind="terminal",
            thread_id="test-thread",
            turn_id="test-turn",
            terminal_status="completed",
            local_tasks_done=True,
        )
        if checkpoint_current:
            first.inbox.advance_checkpoint(42, 100)
    finally:
        first.inbox.close()

    future = datetime.now(UTC) + timedelta(days=8)
    path = config.state_dir / "inbound.sqlite3"
    with TelegramInbox(path, clock=lambda: future) as inbox:
        monitor = bridge.DurableInboundMonitor(inbox, enabled=True)
        monitor.reconciliation_transport_hook = lambda: True
        assert inbox.event_state(old_event_id) == "reply_verified"
        fresh = _message(200, peer=43, at=future)
        client.messages[200] = fresh
        # A startup callback can precede the previously queued history sweep.
        asyncio.run(bridge._capture_incoming_event(monitor, fresh))
        if checkpoint_current:
            assert old_event_id not in {event["event_id"] for event in inbox.events()}
        asyncio.run(bridge._reconcile_incoming_history(client, monitor))
        assert inbox.health()["intake"]["state"] == "ready" and client.sent == 1
    with sqlite3.connect(path) as independent:
        open_locators = independent.execute("SELECT peer_id,message_id FROM events WHERE state='open'").fetchall()
    assert open_locators == [(43, 200)]


def test_capacity_keeps_checkpoint_before_missing_message(tmp_path):
    _config, monitor = _runtime(tmp_path, max_events=1)
    client = Client([_message(100), _message(101)])
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert monitor.inbox.checkpoint(42) == 100
    assert monitor.status()["open_events"] == 1
    assert monitor.inbox.gaps()[0]["message_id"] == 101
    assert monitor.reconcile_requested.is_set() is False
    monitor.inbox.close()


@pytest.mark.parametrize("existing_marker", [False, True])
def test_capacity_keeps_exact_gap_for_nonconsecutive_messages(tmp_path, monkeypatch, existing_marker):
    _config, monitor = _runtime(tmp_path, max_events=1)
    monitor.transport_ready = True
    now = datetime.now(UTC)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    monitor.inbox.duty_set(True, at=(now - timedelta(minutes=10)).isoformat())
    prefix = _message(100, at=now - timedelta(minutes=45))
    missing = _message(105, at=now - timedelta(minutes=40))
    next_missing = _message(110, at=now - timedelta(minutes=35))
    prefix_ref = monitor.record(prefix, source_kind="bot")

    class BotClient(Client):
        async def iter_dialogs(self, **options):
            async for dialog in super().iter_dialogs(**options):
                dialog.entity.bot = True
                yield dialog

    client = BotClient([prefix, missing])

    async def scenario():
        if existing_marker:
            with monkeypatch.context() as budget:
                budget.setattr(bridge, "MAX_RECONCILE_MESSAGES", 1)
                await bridge._reconcile_incoming_history(client, monitor)
            marker = monitor.inbox.gaps()[0]
            assert (marker["message_id"], marker["reason_code"]) == (101, "history_reconciliation_incomplete")
            monitor.reconcile_requested.clear()

        await bridge._reconcile_incoming_history(client, monitor)
        gap = monitor.inbox.gaps()[0]
        assert (gap["message_id"], gap["reason_code"]) == (missing.id, "capacity")
        assert monitor.inbox.checkpoint(42) == prefix.id
        assert not monitor.reconcile_requested.is_set()

        client.messages.clear()
        monitor.mark_no_reply_needed(prefix_ref)
        assert monitor.reconcile_requested.is_set()
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.intake_reconciliation() == "in_progress"
        assert monitor.inbox.health()["intake"] == {"state": "held", "error_code": "inbound_monitor_full"}
        assert any(window["closed_at"] for window in monitor.inbox.recovery_windows())
        assert monitor.inbox.gaps() == [gap]

        client.messages.update({missing.id: missing, next_missing.id: next_missing})
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.inbox.checkpoint(42) == missing.id
        next_gap = monitor.inbox.gaps()[0]
        assert (next_gap["message_id"], next_gap["reason_code"]) == (next_missing.id, "capacity")
        missing_ref = next(row["event_id"] for row in monitor.events() if row["state"] == "bot_pending")
        monitor.mark_no_reply_needed(missing_ref)
        assert monitor.reconcile_requested.is_set()
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.intake_reconciliation() == "complete"
        assert monitor.inbox.checkpoint(42) == next_missing.id
        assert monitor.inbox.gaps() == []
        assert all(window["closed_at"] is None for window in monitor.inbox.recovery_windows())
        assert client.sent == 0

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


def test_bot_dispositions_resume_capacity_recovery_once(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path, max_events=2)
    monitor.transport_ready = True
    bots = [_message(100, peer=41), _message(102, peer=43)]
    bot_ids = [monitor.record(message, source_kind="bot") for message in bots]
    missing = _message(101, peer=42)

    class CountingClient(Client):
        scans = 0

        async def iter_dialogs(self, **kwargs):
            self.scans += 1
            async for dialog in super().iter_dialogs(**kwargs):
                dialog.entity.bot = dialog.id in {41, 43}
                yield dialog

        async def send_message(self, *_args, **_kwargs):
            raise AssertionError("reconciliation must not send a replay")

    client = CountingClient([*bots, missing])

    async def scenario():
        sweep_finished = asyncio.Event()

        async def no_notifications(*_args):
            sweep_finished.set()

        monkeypatch.setattr(bridge, "_deliver_incident_notifications", no_notifications)
        monitor.request_reconciliation()
        worker = asyncio.create_task(bridge._reconcile_incoming_loop(client, config, monitor))
        try:
            await asyncio.wait_for(sweep_finished.wait(), timeout=2)
            assert monitor.status()["intake_health"] == {"state": "held", "error_code": "inbound_monitor_full"}
            assert monitor.status()["gap_count"] == 1
            assert monitor.inbox.checkpoint(missing.chat_id) == 0
            assert not monitor.reconcile_requested.is_set()
            signal_revision = monitor.reconciliation_signal_revision
            sweep_finished.clear()

            for event_id in bot_ids:
                result = await bridge._handle_operation(
                    client,
                    config,
                    {"operation": "monitor_mark", "event_id": event_id, "disposition": "no_reply_needed"},
                    inbound_monitor=monitor,
                )
                assert result == {"ok": True, "event": {"event_id": event_id, "state": "no_reply_needed"}}
            assert monitor.reconcile_requested.is_set()
            assert monitor.reconciliation_signal_revision == signal_revision + 1

            await asyncio.wait_for(sweep_finished.wait(), timeout=2)
            assert client.scans == 2
            assert not monitor.reconcile_requested.is_set()
            assert monitor.intake_reconciliation() == "complete"
            assert monitor.status()["gap_count"] == 0
            assert monitor.status()["bot_pending_events"] == 0
            assert monitor.status()["pending_events"] == 1
            assert monitor.inbox.checkpoint(missing.chat_id) == missing.id
            client_refs = [monitor.resolve(row["event_id"]) for row in monitor.events() if row["state"] == "open"]
            assert [(ref.peer_id, ref.message_id) for ref in client_refs] == [(missing.chat_id, missing.id)]
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            monitor.inbox.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("enabled", "intake_error"),
    [(True, None), (True, "history_reconciliation_failed"), (False, "inbound_monitor_full")],
)
def test_bot_disposition_does_not_schedule_unrelated_reconciliation(tmp_path, enabled, intake_error):
    config, monitor = _runtime(tmp_path)
    try:
        event_id = monitor.record(_message(100), source_kind="bot")
        monitor.inbox.duty_set(enabled)
        monitor.capture_enabled = enabled
        monitor.inbox.set_health("intake", "held" if intake_error else "ready", intake_error)
        request = {"operation": "monitor_mark", "event_id": event_id, "disposition": "no_reply_needed"}

        with pytest.raises(bridge.BridgeError, match="inbound_disposition_invalid"):
            asyncio.run(
                bridge._handle_operation(
                    object(), config, {**request, "disposition": "reply_verified"}, inbound_monitor=monitor
                )
            )
        assert monitor.inbox.event_state(event_id) == "bot_pending"
        assert not monitor.reconcile_requested.is_set()

        result = asyncio.run(bridge._handle_operation(object(), config, request, inbound_monitor=monitor))
        assert result["event"]["state"] == "no_reply_needed"
        assert not monitor.reconcile_requested.is_set()
        assert monitor.reconciliation_signal_revision == 0
    finally:
        monitor.inbox.close()


def test_history_storage_failure_is_not_reported_as_capacity(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    client = Client([_message(100), _message(101)])
    monitor.inbox._db.execute(
        "CREATE TRIGGER fail_history_insert BEFORE INSERT ON events WHEN NEW.message_id=101 "
        "BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END"
    )
    monitor.inbox._db.commit()

    async def no_notifications(*_args):
        return None

    monkeypatch.setattr(bridge, "_deliver_incident_notifications", no_notifications)

    async def scenario():
        monitor.request_reconciliation()
        task = asyncio.create_task(bridge._reconcile_incoming_loop(client, config, monitor))
        try:
            await asyncio.sleep(0)
            assert monitor.inbox.health()["intake"] == {
                "state": "held",
                "error_code": "history_reconciliation_failed",
            }
            assert monitor.inbox.checkpoint(42) == 0
            assert [monitor.resolve(event["event_id"]).message_id for event in monitor.inbox.events()] == [100]
            assert not monitor.reconcile_requested.is_set()
            assert monitor.reconciliation_transport_retries == 0

            monitor.inbox._db.execute("DROP TRIGGER fail_history_insert")
            monitor.inbox._db.commit()
            monitor.request_reconciliation()
            await asyncio.sleep(0)
            assert monitor.inbox.health()["intake"] == {"state": "ready", "error_code": None}
            assert monitor.inbox.checkpoint(42) == 101
            assert [monitor.resolve(event["event_id"]).message_id for event in monitor.inbox.events()] == [100, 101]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


def test_history_health_write_failure_terminates_recovery_task(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    client = Client([_message(100)])
    monitor.inbox._db.execute(
        "CREATE TRIGGER fail_history_insert BEFORE INSERT ON events "
        "BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END"
    )
    monitor.inbox._db.commit()

    def fail_health(**_kwargs):
        raise InboxError("inbox_storage_failed")

    monkeypatch.setattr(monitor.inbox, "set_health", fail_health)

    async def scenario():
        monitor.request_reconciliation()
        task = asyncio.create_task(bridge._reconcile_incoming_loop(client, config, monitor))
        with pytest.raises(bridge.BridgeError, match="telegram_transport_disconnected") as error:
            await bridge._await_daemon_task(task)
        assert isinstance(error.value.__cause__, InboxError)
        assert monitor.inbox.checkpoint(42) == 0
        assert monitor.inbox.events() == []
        assert not monitor.reconcile_requested.is_set()

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


def test_history_duty_opening_second_is_held_without_replay(tmp_path):
    at = datetime.now(UTC).replace(microsecond=700000)
    inbox = TelegramInbox(tmp_path / "state" / "inbound.sqlite3")
    inbox.configure_instructions("/test/snapshot", REVISION)
    inbox.duty_set(True, at=at.isoformat())
    monitor = bridge.DurableInboundMonitor(inbox, enabled=True)
    monitor.reconciliation_transport_hook = lambda: True
    client = Client([_message(100, at=at.replace(microsecond=0))])
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert monitor.status()["open_events"] == 1
    assert inbox.active_jobs()[0]["state"] == "needs_review"
    assert inbox.active_jobs()[0]["reason_code"] == "duty_boundary_ambiguous"
    assert inbox.claim(instruction_root="/test/snapshot", instruction_revision=REVISION) is None
    inbox.close()


def test_dialogue_cursor_resumes_past_bounded_page(tmp_path, monkeypatch):
    _config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    client = Client([_message(100, peer=42), _message(101, peer=43), _message(102, peer=44)])
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    cursor = monitor.inbox.reconciliation_cursor()
    assert cursor["peer_id"] == 43
    assert monitor.status()["open_events"] == 2
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert monitor.status()["open_events"] == 3
    assert monitor.inbox.reconciliation_cursor() is None
    assert monitor.inbox.health()["intake"]["state"] == "ready"
    monitor.inbox.close()


class NonprivatePrefixClient(Client):
    def __init__(self, count, *, unusable=None, on_resume=None):
        from telethon import utils
        from telethon.tl.types import InputPeerChannel, InputPeerChat

        self.private = _message(count + 1)
        super().__init__([self.private])
        self.offsets = []
        self.private_reads = 0
        self.on_resume = on_resume
        self.dialogs = []
        stamp = self.private.date + timedelta(seconds=1)
        for message_id in range(1, count + 1):
            peer = InputPeerChat(message_id) if message_id % 2 else InputPeerChannel(message_id, access_hash=7)
            peer_id = utils.get_peer_id(peer)
            message = SimpleNamespace(id=message_id, chat_id=peer_id, date=stamp)
            if unusable == "naive-date":
                message.date = stamp.replace(tzinfo=None)
            elif unusable == "wrong-message-peer":
                message.chat_id = 123456
            if unusable == "missing-input-peer":
                peer = None
            elif unusable == "wrong-input-peer":
                peer = InputPeerChat(999)
            elif unusable == "invalid-input-peer":
                peer = InputPeerChat(None)
            self.dialogs.append(SimpleNamespace(id=peer_id, is_user=False, input_entity=peer, message=message))
        self.dialogs.append(SimpleNamespace(id=42, is_user=True, entity=User(42), message=self.private))

    async def iter_dialogs(self, *, limit, **offset):
        assert limit == bridge.MAX_RECONCILE_DIALOGS + 1
        index = offset.get("offset_id", 0)
        self.offsets.append(index)
        if index:
            anchor = self.dialogs[index - 1]
            assert offset == {
                "offset_id": index,
                "offset_date": anchor.message.date,
                "offset_peer": anchor.input_entity,
                "ignore_pinned": True,
            }
            if self.on_resume == "empty":
                return
        start = 0 if self.on_resume == "repeat" else index
        for dialog in self.dialogs[start : start + limit]:
            yield dialog

    async def iter_messages(self, entity, **kwargs):
        assert entity == 42, "non-private history must not be read"
        self.private_reads += 1
        async for message in super().iter_messages(entity, **kwargs):
            yield message

    async def get_messages(self, *_args, **_kwargs):
        raise AssertionError("continuation must not read its skipped group or channel anchor")

    async def send_message(self, *_args, **_kwargs):
        raise AssertionError("reconciliation must not send")


@pytest.mark.parametrize("pages", [1, 2])
def test_nonprivate_page_prefix_recovers_private_events_without_persisting_group_offsets(tmp_path, pages):
    _config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True
    limit = bridge.MAX_RECONCILE_DIALOGS
    client = NonprivatePrefixClient(limit * pages)
    try:
        for _ in range(pages):
            monitor.reconcile_requested.clear()
            asyncio.run(bridge._reconcile_incoming_history(client, monitor))
            assert monitor.reconcile_requested.is_set()
            assert monitor.inbox.reconciliation_cursor() is None
            assert monitor.inbox.checkpoints() == [] and monitor.inbox.events() == []
        monitor.reconcile_requested.clear()
        asyncio.run(bridge._reconcile_incoming_history(client, monitor))
        assert client.offsets == [offset * limit for offset in range(pages + 1)]
        assert client.private_reads == 1
        assert monitor.intake_reconciliation() == "complete"
        assert not monitor.reconcile_requested.is_set() and monitor.reconciliation_nonprivate_offset is None
        assert [row["peer_id"] for row in monitor.inbox.checkpoints()] == [42]
        (event,) = monitor.inbox.events()
        assert monitor.resolve(event["event_id"]).message_id == client.private.id
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize(
    "unusable", ["naive-date", "wrong-message-peer", "missing-input-peer", "wrong-input-peer", "invalid-input-peer"]
)
def test_unusable_nonprivate_page_offset_fails_closed(tmp_path, monkeypatch, unusable):
    _config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    client = NonprivatePrefixClient(2, unusable=unusable)
    try:
        with pytest.raises(bridge.BridgeError, match="reconciliation_cursor_unavailable"):
            asyncio.run(bridge._reconcile_incoming_history(client, monitor))
        assert client.offsets == [0] and client.private_reads == 0
        assert not monitor.reconcile_requested.is_set()
        assert monitor.inbox.reconciliation_cursor() is None and monitor.inbox.events() == []
    finally:
        monitor.inbox.close()


def test_unusable_nonprivate_dialog_does_not_block_private_dialog_within_page(tmp_path, monkeypatch):
    _config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    client = NonprivatePrefixClient(1, unusable="invalid-input-peer")
    try:
        asyncio.run(bridge._reconcile_incoming_history(client, monitor))
        assert client.offsets == [0] and client.private_reads == 1
        assert len(monitor.inbox.events()) == 1
        assert not monitor.reconcile_requested.is_set()
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("on_resume", ["repeat", "empty"])
def test_inconsistent_nonprivate_continuation_cannot_complete_or_repeat(tmp_path, monkeypatch, on_resume):
    _config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    client = NonprivatePrefixClient(2, on_resume=on_resume)
    try:
        asyncio.run(bridge._reconcile_incoming_history(client, monitor))
        monitor.reconcile_requested.clear()
        with pytest.raises(bridge.BridgeError, match="reconciliation_cursor_unavailable"):
            asyncio.run(bridge._reconcile_incoming_history(client, monitor))
        assert client.offsets == [0, 2] and client.private_reads == 0
        assert not monitor.reconcile_requested.is_set()
        assert monitor.intake_reconciliation() != "complete"
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("change_transport", [False, True])
def test_nonprivate_page_offset_is_reset_on_fence_change(tmp_path, monkeypatch, change_transport):
    _config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    client = NonprivatePrefixClient(2)

    def sweep():
        monitor.reconcile_requested.clear()
        asyncio.run(bridge._reconcile_incoming_history(client, monitor))

    try:
        sweep()
        if change_transport:
            monitor.reconciliation_transport_generation += 1
        else:
            client.update_revision += 1
        sweep()
        if not change_transport:
            assert monitor.reconciliation_nonprivate_offset is None
            assert monitor.inbox.health()["intake"]["error_code"] == "history_reconciliation_changed"
            sweep()
        sweep()
        assert client.offsets == ([0, 0, 2] if change_transport else [0, 2, 0, 2])
        assert monitor.inbox.health()["intake"]["state"] == "ready"
        assert len(monitor.inbox.events()) == 1
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("disappearances", [1, 2])
def test_disappearing_dialogue_cursor_restarts_once_then_waits_for_private_update(
    tmp_path, monkeypatch, disappearances
):
    config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True
    now = datetime.now(UTC)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    monitor.inbox.duty_set(True, at=(now - timedelta(minutes=10)).isoformat())
    deleted = []

    class DisappearingAnchorClient(Client):
        async def get_messages(self, entity, *, ids=None, **options):
            if entity is None and type(ids) is int and len(deleted) < disappearances:
                deleted.append(ids)
                del self.messages[ids]
                self.update_revision += 1
                assert monitor.inbox.duty_windows()[0]["recovered_at"] is None
                return None
            return await super().get_messages(entity, ids=ids, **options)

    client = DisappearingAnchorClient(
        [_message(100 + offset, peer=42 + offset, at=now - timedelta(minutes=45)) for offset in range(4)]
    )

    async def no_notifications(*_args):
        return None

    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    monkeypatch.setattr(bridge, "_deliver_incident_notifications", no_notifications)

    async def scenario():
        monitor.request_reconciliation()
        monitor.reconciliation_transport_retries = 1
        task = asyncio.create_task(bridge._reconcile_incoming_loop(client, config, monitor))
        try:
            await asyncio.sleep(0)
            assert deleted == [101, 102][:disappearances]
            assert monitor.reconciliation_transport_retries == 1
            assert monitor.inbox.reconciliation_cursor() is None
            assert monitor.inbox.checkpoint(42) == 100 and monitor.inbox.checkpoint(43) == 101
            if disappearances == 2:
                assert monitor.intake_reconciliation() == "held"
                assert monitor.inbox.health()["intake"]["error_code"] == "history_reconciliation_changed"
                assert monitor.reconciliation_stopped and not monitor.reconcile_requested.is_set()
                assert monitor.inbox.checkpoint(44) == 102 and monitor.inbox.checkpoint(45) == 0
                assert monitor.inbox.duty_windows()[0]["recovered_at"] is None
                monitor.note_reconciliation_update(_message(104, peer=45))
                await asyncio.sleep(0)
            assert monitor.intake_reconciliation() == "complete"
            assert not monitor.reconciliation_stopped and not monitor.reconcile_requested.is_set()
            assert monitor.inbox.checkpoint(45) == 103
            assert monitor.inbox.duty_windows()[0]["recovered_at"] is not None
            assert [monitor.resolve(event["event_id"]).message_id for event in monitor.inbox.events()] == [
                100,
                101,
                102,
                103,
            ]
            assert client.sent == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


def _moving_history_runtime(tmp_path):
    config, monitor = _runtime(tmp_path)
    now = datetime.now(UTC).replace(microsecond=0)
    monitor.inbox.duty_set(False, at=(now - timedelta(minutes=30)).isoformat())
    monitor.inbox.duty_set(True, at=(now - timedelta(minutes=5)).isoformat())
    client = DateOrderedClient(
        [
            _message(200, peer=42, out=True, at=now - timedelta(minutes=10)),
            _message(190, peer=43, out=True, at=now - timedelta(minutes=15)),
            _message(100, peer=44, at=now - timedelta(minutes=45)),
            _message(180, peer=44, out=True, at=now - timedelta(minutes=20)),
        ]
    )
    return config, monitor, client, now


def test_moved_dialogue_rescans_prefix_before_ready_or_recovering_window(tmp_path, monkeypatch):
    _config, monitor, client, now = _moving_history_runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)

    async def sweep():
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)

    async def scenario():
        await sweep()
        assert monitor.inbox.reconciliation_cursor()["peer_id"] == 43
        assert monitor.inbox.events() == []
        client.messages[300] = _message(300, peer=44, out=True, at=now - timedelta(minutes=1))
        client.update_revision += 1
        await sweep()
        assert client.dialog_calls[1] == []
        assert monitor.inbox.events() == []
        assert monitor.inbox.health()["intake"] == {
            "state": "held",
            "error_code": "history_reconciliation_changed",
        }
        assert monitor.inbox.duty_windows()[0]["recovered_at"] is None
        assert monitor.inbox.reconciliation_cursor() is None and monitor.reconcile_requested.is_set()
        await sweep()
        assert monitor.inbox.resolve(monitor.inbox.events()[0]["event_id"]).message_id == 100
        assert monitor.inbox.duty_windows()[0]["recovered_at"] is None
        await sweep()
        assert monitor.inbox.health()["intake"]["state"] == "ready"
        assert monitor.inbox.duty_windows()[0]["recovered_at"] is not None
        assert not monitor.reconcile_requested.is_set()

    asyncio.run(scenario())
    monitor.inbox.close()


def test_restart_discards_unfenced_cursor_preserving_peer_checkpoints(tmp_path, monkeypatch):
    config, monitor, client, now = _moving_history_runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_DIALOGS", 2)
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert monitor.inbox.checkpoint(42) == 200
    assert monitor.inbox.reconciliation_cursor()["peer_id"] == 43
    monitor.inbox.close()
    client.messages[300] = _message(300, peer=44, out=True, at=now - timedelta(minutes=1))
    client.update_revision += 1
    restarted = bridge.DurableInboundMonitor(TelegramInbox(config.state_dir / "inbound.sqlite3"), enabled=True)
    restarted.reconciliation_transport_hook = lambda: True
    asyncio.run(bridge._reconcile_incoming_history(client, restarted))
    assert client.dialog_calls[1][0] == 44
    assert restarted.inbox.resolve(restarted.inbox.events()[0]["event_id"]).message_id == 100
    assert restarted.inbox.checkpoint(42) == 200
    assert restarted.inbox.health()["intake"]["state"] == "held"
    restarted.reconcile_requested.clear()
    asyncio.run(bridge._reconcile_incoming_history(client, restarted))
    assert restarted.inbox.health()["intake"]["state"] == "ready"
    assert restarted.inbox.reconciliation_cursor() is None
    restarted.inbox.close()


def test_continuously_changing_history_stops_after_one_rescan_until_new_event(tmp_path):
    _config, monitor = _runtime(tmp_path)

    class ChangingClient(DateOrderedClient):
        async def __call__(self, request):
            self.update_revision += 1
            return await super().__call__(request)

    client = ChangingClient([_message(100)])

    async def scenario():
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.reconcile_requested.is_set()
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        assert monitor.reconciliation_stopped and not monitor.reconcile_requested.is_set()
        before = client.update_revision
        await bridge._reconcile_incoming_history(client, monitor)
        assert client.update_revision == before and len(client.dialog_calls) == 2
        assert monitor.inbox.health()["intake"]["state"] == "held"
        new_event = _message(101, out=True)
        client.messages[101] = new_event
        await bridge._capture_incoming_event(monitor, new_event)
        assert monitor.reconcile_requested.is_set() and not monitor.reconciliation_stopped
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        assert len(client.dialog_calls) == 3 and monitor.reconciliation_restarts == 1

    asyncio.run(scenario())
    monitor.inbox.close()


@pytest.mark.parametrize("value", [True, -1, 0x80000000, "1", None])
def test_history_fence_rejects_malformed_update_state(value):
    async def client(_request):
        return SimpleNamespace(pts=value, qts=0, seq=0)

    with pytest.raises(bridge.BridgeError, match="history_state_invalid"):
        asyncio.run(bridge._reconciliation_state_fence(client))


def test_history_contract_failure_holds_without_automatic_retry(tmp_path):
    config, monitor = _runtime(tmp_path)

    async def scenario():
        monitor.request_reconciliation()
        task = asyncio.create_task(bridge._reconcile_incoming_loop(object(), config, monitor))
        try:
            await asyncio.sleep(0)
            assert monitor.inbox.health()["intake"] == {
                "state": "held",
                "error_code": "history_reconciliation_failed",
            }
            assert monitor.reconciliation_fence is None and not monitor.reconcile_requested.is_set()
            assert monitor.inbox.events() == []
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    monitor.inbox.close()


def test_message_budget_replays_remaining_prefix(tmp_path, monkeypatch):
    _config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "MAX_RECONCILE_MESSAGES", 2)
    client = Client([_message(100), _message(101), _message(102)])
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert monitor.inbox.checkpoint(42) == 101
    assert monitor.status()["open_events"] == 2
    asyncio.run(bridge._reconcile_incoming_history(client, monitor))
    assert monitor.status()["open_events"] == 3
    assert monitor.inbox.gaps() == []
    monitor.inbox.close()


def test_subscription_actual_socket_snapshot_changes_and_denial(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    monkeypatch.setattr(bridge, "_require_root_client", lambda _writer: None)

    async def scenario():
        server = await asyncio.start_unix_server(
            lambda reader, writer: bridge._serve_client(object(), config, reader, writer, inbound_monitor=monitor),
            path=str(config.socket_path),
        )
        async with server:
            reader, writer = await asyncio.open_unix_connection(str(config.socket_path))
            writer.write(b'{"operation":"job_subscribe"}\n')
            await writer.drain()
            first = json.loads(await reader.readline())
            await bridge._capture_incoming_event(monitor, _message(100))
            second = json.loads(await asyncio.wait_for(reader.readline(), 1))
            assert set(first) == {"ok", "generation"}
            assert second["generation"] > first["generation"]
            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0)
        server.close()
        await server.wait_closed()

    asyncio.run(scenario())
    monitor.inbox.close()


def test_job_active_ipc_pages_large_held_queue_without_instruction_bodies(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    long_root = "/test/snapshot/" + "a" * 3900
    monitor.inbox.import_references(
        [
            {
                "event_id": f"inbound-{index + 1}",
                "peer_id": index + 1,
                "message_id": index + 1,
                "received_at": datetime.now(UTC).isoformat(),
                "state": "open",
            }
            for index in range(200)
        ],
        instruction_root=long_root,
        instruction_revision=REVISION,
    )
    monkeypatch.setattr(bridge, "_require_root_client", lambda _writer: None)

    async def scenario():
        server = await asyncio.start_unix_server(
            lambda reader, writer: bridge._serve_client(object(), config, reader, writer, inbound_monitor=monitor),
            path=str(config.socket_path),
        )
        seen = []
        cursor = None
        async with server:
            while True:
                reader, writer = await asyncio.open_unix_connection(str(config.socket_path))
                writer.write(bridge._canonical_json({"operation": "job_active", "after_job_id": cursor}) + b"\n")
                await writer.drain()
                payload = await reader.readline()
                response = json.loads(payload)
                assert response["ok"] is True and len(response["jobs"]) == 50
                assert len(payload) < bridge.MAX_REQUEST_BYTES and long_root.encode() not in payload
                assert all("instruction_root" not in row and "effects" not in row for row in response["jobs"])
                assert all(row["state"] == "needs_review" for row in response["jobs"])
                seen.extend(row["job_id"] for row in response["jobs"])
                cursor = response["next_job_id"]
                writer.close()
                await writer.wait_closed()
                if cursor is None:
                    break
        assert len(seen) == 200 and len(set(seen)) == 200

    asyncio.run(scenario())
    monitor.inbox.close()


def test_job_active_cli_preserves_page_arguments():
    args = bridge.build_parser().parse_args(
        ["--account", "work", "job-active", "--limit", "2", "--after-job-id", "job-" + "a" * 32]
    )
    assert bridge._job_cli_request(args) == {
        "operation": "job_active",
        "limit": 2,
        "after_job_id": "job-" + "a" * 32,
    }


def test_execution_pause_rpc_uses_separate_revision_after_new_intake(tmp_path):
    config, monitor = _runtime(tmp_path)
    status = monitor.inbox.status()
    revision = status["execution_revision"]
    monitor.record(_message(100))
    request = {"operation": "job_execution_set", "paused": True, "expected_revision": revision}
    response = asyncio.run(bridge._handle_operation(object(), config, request, inbound_monitor=monitor))
    assert response["status"]["execution_paused"] is True
    assert response["status"]["execution_revision"] == revision + 1
    assert monitor.generation == monitor.inbox.generation
    with pytest.raises(InboxError, match="inbox_execution_revision_conflict"):
        asyncio.run(bridge._handle_operation(object(), config, request | {"paused": False}, inbound_monitor=monitor))
    with pytest.raises(bridge.BridgeError, match="job_execution_paused_invalid"):
        asyncio.run(bridge._handle_operation(object(), config, request | {"paused": 1}, inbound_monitor=monitor))
    assert monitor.inbox.status()["execution_paused"] is True
    monitor.inbox.close()


@pytest.mark.skipif(os.geteuid() != 0, reason="production bridge control is root-only")
def test_execution_control_requires_a_complete_request_frame(tmp_path):
    async def scenario():
        config, monitor = _runtime(tmp_path)
        path = str(tmp_path / "b.sock")
        before = monitor.inbox.status()
        request = bridge._canonical_json(
            {"operation": "job_execution_set", "paused": True, "expected_revision": before["execution_revision"]}
        )

        async def serve(reader, writer):
            await bridge._serve_client_request(object(), config, reader, writer, inbound_monitor=monitor)

        async def exchange(delimiter):
            reader, writer = await asyncio.open_unix_connection(path)
            try:
                writer.write(request + delimiter)
                await writer.drain()
                writer.write_eof()
                return json.loads(await asyncio.wait_for(reader.readline(), 1))
            finally:
                writer.close()
                await writer.wait_closed()

        try:
            async with await asyncio.start_unix_server(serve, path=path):
                assert await exchange(b"") == {"ok": False, "error": "request_invalid"}
                assert monitor.inbox.status() == before

                complete = await exchange(b"\n")
                assert complete["ok"] is True
                assert complete["status"]["execution_paused"] is True
                assert complete["status"]["execution_revision"] == before["execution_revision"] + 1
                assert monitor.inbox.status()["execution_revision"] == complete["status"]["execution_revision"]
        finally:
            monitor.inbox.close()

    asyncio.run(scenario())


def test_root_gate_rejects_nonroot_peer_credentials():
    class Connection:
        def getsockopt(self, *_args):
            import struct

            return struct.pack("3i", 1, 1001, 1001)

    writer = SimpleNamespace(get_extra_info=lambda _key: Connection())
    with pytest.raises(bridge.BridgeError, match="job_control_permission_denied"):
        bridge._require_root_client(writer)


def test_migration_import_is_atomic_and_held(tmp_path):
    config, monitor = _runtime(tmp_path)
    references = [
        {
            "event_id": "inbound-123",
            "peer_id": 42,
            "message_id": 100,
            "received_at": datetime.now(UTC).isoformat(),
            "state": "reply_verified",
        }
    ]
    response = asyncio.run(
        bridge._handle_job_operation(
            object(),
            config,
            {
                "operation": "job_import_legacy",
                "events": references,
                "instruction_root": "/test/snapshot",
                "instruction_revision": REVISION,
            },
            monitor,
        )
    )
    assert response["imported"] == 1
    assert monitor.resolve("inbound-123").message_id == 100
    assert monitor.inbox.active_jobs()[0]["state"] == "needs_review"
    assert monitor.require_open("inbound-123")
    monitor.inbox.close()


@pytest.mark.parametrize(
    "state", ["claimed", "running", "needs_review", "unknown_effect", "wrong_lease", "stale_revision"]
)
def test_retired_owner_control_is_read_only_and_keeps_claim_guards(tmp_path, monkeypatch, state):
    config, monitor = _runtime(tmp_path)
    source = _message(100, text="/automations")
    monitor.record(source)
    job = _job(monitor, running=state in {"running", "unknown_effect"})
    if state == "needs_review":
        job = monitor.inbox.needs_review(
            job_id=job["job_id"], lease=job["lease"], expected_revision=job["revision"], reason_code="synthetic_hold"
        )
    if state == "unknown_effect":
        key = monitor.inbox.reserve_effect(
            job_id=job["job_id"],
            lease=job["lease"],
            expected_revision=job["revision"],
            kind="result",
            text_sha256="a" * 64,
            peer_id=42,
            reply_to_message_id=100,
        )
        monitor.inbox.mark_effect_intent(key)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("retired owner ingress must not read identity, messages or call an adapter")

    monitor.automation_coordinator = SimpleNamespace(adapter=SimpleNamespace(handle=forbidden))
    monkeypatch.setattr(bridge, "_owner_peer_id", forbidden)
    client = SimpleNamespace(get_messages=forbidden, send_message=forbidden)
    request = {
        "operation": "job_owner_control",
        "job_id": job["job_id"],
        "lease": job["lease"],
        "expected_revision": job["revision"],
    }
    if state == "wrong_lease":
        request["lease"] += "stale"
    if state == "stale_revision":
        request["expected_revision"] += 1
    before = monitor.inbox.read_job(job["job_id"])
    if state == "claimed":
        result = asyncio.run(bridge._handle_job_operation(client, config, request, monitor))
        assert result == {"ok": True, "handled": False, "job": before}
    else:
        with pytest.raises(bridge.BridgeError, match="job_owner_control_state_invalid"):
            asyncio.run(bridge._handle_job_operation(client, config, request, monitor))
    assert monitor.inbox.read_job(job["job_id"]) == before
    monitor.inbox.close()


def test_incident_delivery_serializes_with_customer_ledger(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)
    source = _message(100)
    monitor.record(source)
    job = _job(monitor)
    monitor.transport_ready = True
    monitor.inbox.set_health("codex", "held", "known_failure")
    monkeypatch.setattr(bridge, "_owner_peer_id", lambda *_args, **_kwargs: 84)

    async def owner(_client, _config):
        return 84, {"id": 84, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_owner_target", owner)

    async def scenario():
        reached_send = asyncio.Event()
        release_send = asyncio.Event()

        class PausedClient(Client):
            async def send_message(self, entity, text, **kwargs):
                if entity == 42:
                    reached_send.set()
                    await release_send.wait()
                return await super().send_message(entity, text, **kwargs)

        client = PausedClient([source])
        dry = await _send(client, config, monitor, job, kind="result", text="Ready")

        async def customer_send():
            async with bridge._MUTATION_LOCK:
                return await _send(client, config, monitor, job, kind="result", text="Ready", mode="apply", dry=dry)

        customer = asyncio.create_task(customer_send())
        await reached_send.wait()
        notification = asyncio.create_task(bridge._deliver_incident_notifications(client, config, monitor))
        await asyncio.sleep(0)
        assert notification.done() is False
        release_send.set()
        result = await customer
        await notification
        ledger = bridge._load_idempotency(config.state_dir / "idempotency.json")
        assert ledger[result["receipt_key"]]["readback_verified"] is True
        owner_entries = [entry for entry in ledger.values() if entry.get("peer_id") == 84]
        assert len(owner_entries) == 1
        assert owner_entries[0]["readback_verified"] is True
        assert monitor.inbox.pending_notifications() == []

    # A fresh loop-bound lock makes the test independent of earlier RPC loops.
    monkeypatch.setattr(bridge, "_MUTATION_LOCK", asyncio.Lock())
    asyncio.run(scenario())
    monitor.inbox.close()


def test_storage_failure_triggers_fatal_intake_signal(tmp_path, monkeypatch):
    import sqlite3

    _config, monitor = _runtime(tmp_path)

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(monitor.inbox, "record", fail)
    monitor.transport_ready = True
    asyncio.run(bridge._capture_incoming_event(monitor, _message(100)))
    assert monitor.failure_event.is_set() is True
    assert monitor.transport_ready is False
    with pytest.raises(bridge.BridgeError, match="inbound_storage_unavailable"):
        asyncio.run(bridge._await_intake_failure(monitor))
    monitor.inbox.close()


def test_real_sqlite_wrapped_storage_failure_is_fatal_and_accepts_nothing(tmp_path, capsys):
    _config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True
    monitor.inbox._db.execute("PRAGMA query_only=ON")
    asyncio.run(bridge._capture_incoming_event(monitor, _message(100)))
    assert monitor.failure_event.is_set() is True
    assert monitor.failure_code == "inbound_storage_unavailable"
    assert monitor.transport_ready is False
    assert monitor.status()["open_events"] == 0
    assert monitor.inbox.events() == []
    assert "work_telegram_inbox_error=inbound_storage_unavailable" in capsys.readouterr().err
    with pytest.raises(bridge.BridgeError, match="inbound_storage_unavailable"):
        asyncio.run(bridge._await_intake_failure(monitor))
    monitor.inbox.close()


def test_capacity_gap_sends_one_incident_then_recovers_after_room_is_freed(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path, max_events=1)
    monitor.transport_ready = True
    source, missing = _message(100), _message(101)
    client = Client([source, missing])
    monkeypatch.setattr(bridge, "_owner_peer_id", lambda *_args, **_kwargs: 84)

    async def owner(_client, _config):
        return 84, {"id": 84, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_owner_target", owner)

    async def scenario():
        await bridge._capture_incoming_event(monitor, source)
        await bridge._capture_incoming_event(monitor, missing)
        assert monitor.failure_event.is_set() is False and monitor.transport_ready is True
        assert monitor.status()["open_events"] == 1 and monitor.status()["gap_count"] == 1
        assert monitor.inbox.health()["intake"]["error_code"] == "inbound_monitor_full"
        assert monitor.reconcile_requested.is_set() is True
        assert len(monitor.inbox.pending_notifications()) == 1
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        await bridge._deliver_incident_notifications(client, config, monitor)
        assert monitor.reconcile_requested.is_set() is False
        assert monitor.inbox.health()["intake"]["error_code"] == "inbound_monitor_full"
        assert client.sent == 1 and monitor.inbox.pending_notifications() == []
        incident = client.messages[102]
        assert incident.chat_id == 84 and "требуется проверка (intake_inbound_monitor_full)" in incident.message
        assert "Входящие сохраняются" not in incident.message
        await bridge._capture_incoming_event(monitor, missing)
        await bridge._deliver_incident_notifications(client, config, monitor)
        assert monitor.reconcile_requested.is_set() is False and client.sent == 1
        job = _job(monitor)
        await _read_full_history_and_confirm(Client([source, missing]), config, monitor, job)
        result = await bridge._handle_job_operation(
            client,
            config,
            {
                "operation": "job_result",
                "job_id": job["job_id"],
                "lease": job["lease"],
                "expected_revision": job["revision"],
                "outcome": "no_reply_needed",
                "reason_code": "not_actionable",
                "event_ids": job["event_ids"],
                "receipt_keys": [],
            },
            monitor,
        )
        assert result["job"]["state"] == "completed" and monitor.reconcile_requested.is_set() is True
        monitor.reconcile_requested.clear()
        await bridge._reconcile_incoming_history(client, monitor)
        await bridge._deliver_incident_notifications(client, config, monitor)
        assert monitor.inbox.health()["intake"]["state"] == "ready"
        assert monitor.status()["gap_count"] == 0 and monitor.status()["open_events"] == 1
        assert monitor.inbox.checkpoint(42) == 101 and client.sent == 2
        recovery = client.messages[103]
        assert recovery.chat_id == 84 and "сбой устранён (intake_inbound_monitor_full)" in recovery.message
        assert "соединение восстановлено" not in recovery.message
        ledger = bridge._load_idempotency(config.state_dir / "idempotency.json")
        assert len(ledger) == 2 and all(entry["readback_verified"] for entry in ledger.values())
        assert monitor.inbox.pending_notifications() == []
        await bridge._reconcile_incoming_history(client, monitor)
        await bridge._deliver_incident_notifications(client, config, monitor)
        assert client.sent == 2 and monitor.reconcile_requested.is_set() is False

    monkeypatch.setattr(bridge, "_MUTATION_LOCK", asyncio.Lock())
    asyncio.run(scenario())
    monitor.inbox.close()


def test_reconnect_signal_preserves_original_callback_without_polling(tmp_path):
    _config, monitor = _runtime(tmp_path)
    calls = []

    async def original():
        calls.append("telethon")

    sender = SimpleNamespace(_auto_reconnect_callback=original)
    bridge._install_reconnect_signal(SimpleNamespace(_sender=sender), monitor)
    assert monitor.reconcile_requested.is_set() is False
    asyncio.run(sender._auto_reconnect_callback())
    assert calls == ["telethon"]
    assert monitor.reconcile_requested.is_set() is True
    monitor.inbox.close()


def test_events_pagination_and_legacy_file_reject_symlink(tmp_path):
    config, monitor = _runtime(tmp_path)
    for identifier in range(100, 104):
        monitor.record(_message(identifier))
    page = asyncio.run(
        bridge._handle_monitor_operation(object(), config, {"operation": "monitor_events", "limit": 2}, monitor)
    )
    assert page["has_more"] is True
    next_page = asyncio.run(
        bridge._handle_monitor_operation(
            object(),
            config,
            {"operation": "monitor_events", "limit": 2, "after_event_id": page["next_after_event_id"]},
            monitor,
        )
    )
    assert len(next_page["events"]) == 2
    assert next_page["has_more"] is False
    path = tmp_path / "metadata.json"
    path.write_text("[]")
    os.chmod(path, 0o600)
    link = tmp_path / "metadata-link.json"
    link.symlink_to(path)
    with pytest.raises(bridge.BridgeError, match="legacy_references_invalid"):
        bridge._read_legacy_references(link)
    monitor.inbox.close()


@pytest.fixture
def source_media_reply(tmp_path, monkeypatch):
    config, monitor = _runtime(tmp_path)

    async def resolve(_client, _peer):
        return 42, {"id": 42, "kind": "private"}

    monkeypatch.setattr(bridge, "_resolve_peer", resolve)

    class SourceMediaClient(ReadbackClient):
        async def download_media(self, message, *, file):
            assert message.id != 100, "reply-source media must not be downloaded"
            return await super().download_media(message, file=file)

    def prepare(operation, incoming_kind):
        source = _message(100, text="  **raw caption** _source_\n ")
        identity = SimpleNamespace(id=1001, dc_id=2, attributes=[], file_reference=b"old", access_hash=123)
        source.media = SimpleNamespace() if incoming_kind is not None else None
        source.photo = identity if incoming_kind == "photo" else None
        source.document = identity if incoming_kind == "document" else None
        source.file = SimpleNamespace(
            name="incoming.pdf" if incoming_kind == "document" else "incoming.jpg",
            mime_type="application/pdf" if incoming_kind == "document" else "image/jpeg",
            size=128,
        )
        monitor.record(source)
        job = _job(monitor)
        client = SourceMediaClient([source])
        asyncio.run(_read_full_history_and_confirm(client, config, monitor, job))
        payload = (
            {"operation": "send", "peer": "42", "text": "Synthetic answer", "mode": "dry_run"}
            if operation == "send"
            else _media_request(config, operation)
        ) | {
            "job_id": job["job_id"],
            "lease": job["lease"],
            "revision": job["revision"],
            "kind": "result",
            "reply_to_message_id": source.id,
        }

        def call(request):
            return asyncio.run(bridge._handle_operation(client, config, request, inbound_monitor=monitor))

        return SimpleNamespace(
            config=config,
            monitor=monitor,
            source=source,
            identity=identity,
            job=job,
            client=client,
            payload=payload,
            call=call,
        )

    try:
        yield prepare
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("operation", ["send", "send_photo", "send_document"])
@pytest.mark.parametrize("incoming_kind", ["photo", "document"])
def test_reply_rejects_media_replaced_after_dry_run(source_media_reply, request, operation, incoming_kind):
    runtime = source_media_reply(operation, incoming_kind)
    dry = runtime.call(runtime.payload)
    ledger_path = runtime.config.state_dir / "idempotency.json"
    ledger_before = ledger_path.read_bytes() if ledger_path.exists() else None
    job_before = runtime.monitor.inbox.read_job(runtime.job["job_id"])
    fingerprint_before = bridge._message_media_metadata(runtime.source)["fingerprint"]
    runtime.identity.id = 1002
    before_apply = {
        "source_message_id": runtime.source.id,
        "caption_sha256": hashlib.sha256(runtime.source.message.encode()).hexdigest(),
        "last_message_id": max(runtime.client.messages),
        "context_revision": runtime.monitor.inbox.read_job(runtime.job["job_id"])["context_revision"],
        "media_fingerprint": bridge._message_media_metadata(runtime.source)["fingerprint"],
    }
    error = None
    result = None
    try:
        result = runtime.call(
            runtime.payload
            | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": dry["idempotency_key"]}
        )
    except bridge.BridgeError as exc:
        error = str(exc)
    job_after = runtime.monitor.inbox.read_job(runtime.job["job_id"])
    effect = next(effect for effect in job_after["effects"] if effect["effect_key"] == dry["idempotency_key"])
    ledger_after = ledger_path.read_bytes() if ledger_path.exists() else None
    observation = {
        "error": error,
        "result": result,
        "sent": runtime.client.sent,
        "effect_attempted": effect["attempted"],
        "effect_verified": effect["verified"],
        "ledger_changed": ledger_after != ledger_before,
        "ledger_before_sha256": hashlib.sha256(ledger_before).hexdigest() if ledger_before is not None else None,
        "ledger_after_sha256": hashlib.sha256(ledger_after).hexdigest() if ledger_after is not None else None,
        "ledger_entry": json.loads(ledger_after).get(dry["idempotency_key"]) if ledger_after else None,
        "before_apply": before_apply,
        "original_media_fingerprint": fingerprint_before,
        "original_context_revision": job_before["context_revision"],
        "dry_last_message_id": dry["last_message_id"],
    }
    request.node.user_properties.append(("source_media_observation", observation))
    assert before_apply["media_fingerprint"] != fingerprint_before
    assert before_apply["last_message_id"] == dry["last_message_id"] == 100
    assert before_apply["context_revision"] == job_before["context_revision"]
    assert error == "contract_reply_source_changed", observation
    assert result is None and runtime.client.sent == 0
    assert effect["attempted"] == effect["verified"] == 0
    assert ledger_after == ledger_before


@pytest.mark.parametrize("operation", ["send", "send_photo", "send_document"])
def test_reply_media_reference_rotation_preserves_caption_and_replay(source_media_reply, request, operation):
    runtime = source_media_reply(operation, "document" if operation == "send_document" else "photo")
    dry = runtime.call(runtime.payload)
    secret = bridge._ensure_private_key(runtime.config.state_dir / "contract.key")
    token_payload = bridge._decode_contract(dry["contract_token"], secret)
    caption_sha256 = hashlib.sha256(runtime.source.message.encode()).hexdigest()
    fingerprint_before = bridge._message_media_metadata(runtime.source)["fingerprint"]
    runtime.identity.file_reference = b"rotated-reference"
    runtime.identity.access_hash = 456
    apply = runtime.payload | {
        "mode": "apply",
        "contract_token": dry["contract_token"],
        "idempotency_key": dry["idempotency_key"],
    }
    sent = runtime.call(apply)
    replayed = runtime.call(apply)
    effect = runtime.monitor.inbox.read_job(runtime.job["job_id"])["effects"][0]
    request.node.user_properties.append(
        (
            "source_media_observation",
            {
                "sent": runtime.client.sent,
                "verified": sent["verified"],
                "replayed": replayed["replayed"],
                "effect_attempted": effect["attempted"],
                "effect_verified": effect["verified"],
            },
        )
    )
    assert token_payload["reply_message_sha256"] == caption_sha256
    assert bridge._message_media_metadata(runtime.source)["fingerprint"] == fingerprint_before
    assert sent["verified"] is True and replayed["replayed"] is True
    assert runtime.client.sent == 1 and effect["attempted"] == effect["verified"] == 1
    ledger_path = runtime.config.state_dir / "idempotency.json"
    ledger_before = ledger_path.read_bytes()
    runtime.identity.id = 1002
    with pytest.raises(InboxError, match=r"^inbox_context_stale$"):
        runtime.call(runtime.payload)
    proof = runtime.call(
        {
            "operation": "job_effect_readback",
            "job_id": runtime.job["job_id"],
            "lease": runtime.job["lease"],
            "expected_revision": runtime.job["revision"],
            "effect_key": sent["receipt_key"],
        }
    )
    assert proof["verified"] is True and proof["receipt_key"] == sent["receipt_key"]
    assert runtime.client.sent == 1 and ledger_path.read_bytes() == ledger_before


@pytest.mark.parametrize(
    ("operation", "incoming_kind"), [("send", None), ("send_photo", "photo"), ("send_document", "document")]
)
def test_legacy_reply_token_requires_fresh_dry_run(source_media_reply, operation, incoming_kind):
    runtime = source_media_reply(operation, incoming_kind)
    dry = runtime.call(runtime.payload)
    secret = bridge._ensure_private_key(runtime.config.state_dir / "contract.key")
    payload = bridge._decode_contract(dry["contract_token"], secret)
    assert payload["reply_source_media"]["version"] == 1
    assert (payload["reply_source_media"]["fingerprint"] is None) == (incoming_kind is None)
    del payload["reply_source_media"]
    with pytest.raises(bridge.BridgeError, match=r"^contract_invalid$"):
        runtime.call(
            runtime.payload
            | {
                "mode": "apply",
                "contract_token": bridge._issue_contract(secret, payload),
                "idempotency_key": dry["idempotency_key"],
            }
        )
    effect = runtime.monitor.inbox.read_effect(dry["idempotency_key"])
    assert runtime.client.sent == effect["attempted"] == effect["verified"] == 0
    assert not (runtime.config.state_dir / "idempotency.json").exists()
    applied = runtime.call(
        runtime.payload
        | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": dry["idempotency_key"]}
    )
    assert applied["verified"] and runtime.client.sent == 1


@pytest.mark.parametrize("change", ["add", "remove"])
def test_reply_rejects_media_added_or_removed_after_dry_run(source_media_reply, change):
    runtime = source_media_reply("send", None if change == "add" else "photo")
    dry = runtime.call(runtime.payload)
    if change == "add":
        runtime.source.media = SimpleNamespace()
        runtime.source.photo = runtime.identity
    else:
        runtime.source.media = None
        runtime.source.photo = None
    with pytest.raises(bridge.BridgeError, match=r"^contract_reply_source_changed$"):
        runtime.call(
            runtime.payload
            | {"mode": "apply", "contract_token": dry["contract_token"], "idempotency_key": dry["idempotency_key"]}
        )
    effect = runtime.monitor.inbox.read_effect(dry["idempotency_key"])
    assert runtime.client.sent == effect["attempted"] == effect["verified"] == 0
    assert not (runtime.config.state_dir / "idempotency.json").exists()


@pytest.mark.parametrize("operation", ["send", "send_photo", "send_document"])
@pytest.mark.parametrize("known", [True, False])
def test_legacy_reply_ledger_is_held_until_exact_readback(source_media_reply, operation, known):
    runtime = source_media_reply(operation, "document" if operation == "send_document" else "photo")
    dry = runtime.call(runtime.payload)
    apply = runtime.payload | {
        "mode": "apply",
        "contract_token": dry["contract_token"],
        "idempotency_key": dry["idempotency_key"],
    }
    runtime.client.fail_readback = known
    runtime.client.lose_text_response = not known and operation == "send"
    runtime.client.lose_file_response = not known and operation != "send"
    with pytest.raises(OSError):
        runtime.call(apply)
    runtime.client.fail_readback = False
    runtime.client.lose_text_response = False
    runtime.client.lose_file_response = False
    path = runtime.config.state_dir / "idempotency.json"
    ledger = bridge._load_idempotency(path)
    entry = ledger[dry["idempotency_key"]]
    assert entry["message_id"] == (101 if known else 0)
    del entry["reply_source_media"]
    bridge._save_idempotency(path, ledger)
    legacy_bytes = path.read_bytes()
    refreshed = runtime.call(runtime.payload)
    assert refreshed["idempotency_key"] == dry["idempotency_key"]
    expected = (
        "idempotency_key_conflict"
        if known
        else {
            "send": "send_outcome_uncertain",
            "send_photo": "send_photo_outcome_uncertain",
            "send_document": "send_document_outcome_uncertain",
        }[operation]
    )
    with pytest.raises(bridge.BridgeError, match=r"^" + expected + "$"):
        runtime.call(apply | {"contract_token": refreshed["contract_token"]})
    effect = runtime.monitor.inbox.read_effect(dry["idempotency_key"])
    assert runtime.client.sent == effect["attempted"] == 1 and effect["verified"] == 0
    assert path.read_bytes() == legacy_bytes
    runtime.identity.id = 1002
    params = {} if known else {"message_id": 101, "effects_reviewed": True}
    proof = asyncio.run(
        _readback(runtime.client, runtime.config, runtime.monitor, runtime.job, dry["idempotency_key"], **params)
    )
    assert proof["verified"] and proof["receipt_key"] == dry["idempotency_key"]
    assert runtime.client.sent == 1 and runtime.monitor.inbox.read_effect(dry["idempotency_key"])["verified"] == 1
    recovered = bridge._load_idempotency(path)[dry["idempotency_key"]]
    assert recovered["message_id"] == 101 and recovered["readback_verified"]
    assert "reply_source_media" not in recovered
    assert runtime.monitor.status()["open_events"] == 1
    assert runtime.monitor.inbox.read_job(runtime.job["job_id"])["state"] == "running"


def test_unexpected_capture_failure_preserves_gap_and_stops_false_readiness(tmp_path, monkeypatch, capsys):
    config, monitor = _runtime(tmp_path)
    monitor.transport_ready = True

    def malformed(*_args, **_kwargs):
        raise RuntimeError("private provider payload must not be logged")

    monkeypatch.setattr(monitor, "remember_context", malformed)
    asyncio.run(bridge._capture_incoming_event(monitor, _message(100)))
    assert monitor.inbox.events() == []
    assert monitor.inbox.gaps()[0]["peer_id"] == 42
    assert monitor.inbox.gaps()[0]["message_id"] == 100
    assert monitor.inbox.gaps()[0]["reason_code"] == "inbound_capture_failed"
    assert monitor.inbox.health()["intake"] == {"state": "held", "error_code": "inbound_capture_failed"}
    assert monitor.reconcile_requested.is_set()
    assert monitor.failure_event.is_set() and not monitor.transport_ready
    assert monitor.failure_code == "inbound_capture_failed"
    with pytest.raises(bridge.BridgeError, match=r"^inbound_capture_failed$"):
        asyncio.run(bridge._await_intake_failure(monitor))
    errors = capsys.readouterr().err
    assert errors == "work_telegram_inbox_error=inbound_capture_failed\n"
    monitor.inbox.close()
    with TelegramInbox(config.state_dir / "inbound.sqlite3") as restored:
        assert restored.gaps()[0]["message_id"] == 100
        assert restored.health()["intake"]["state"] == "held"


def test_unexpected_capture_failure_with_broken_locator_is_still_visible(tmp_path, capsys):
    _config, monitor = _runtime(tmp_path)

    class MalformedEvent:
        @property
        def chat_id(self):
            raise RuntimeError("provider attribute failed")

        @property
        def out(self):
            raise RuntimeError("provider attribute failed")

    asyncio.run(bridge._capture_incoming_event(monitor, MalformedEvent()))
    assert monitor.inbox.gaps() == [] and monitor.failure_event.is_set()
    assert monitor.inbox.health()["intake"]["error_code"] == "inbound_capture_failed"
    assert "provider attribute" not in capsys.readouterr().err
    monitor.inbox.close()


def test_separate_client_uid_can_only_use_its_live_job(tmp_path, monkeypatch):
    from dataclasses import replace

    config, monitor = _runtime(tmp_path)
    config = replace(config, account="work", client_uid=10001)
    monitor.record(_message(100))
    job = _job(monitor)
    binding = {"job_id": job["job_id"], "lease": job["lease"]}
    request = {"operation": "job_read", **binding}

    async def call(payload, *, uid=10001):
        monkeypatch.setattr(bridge, "_caller_uid", lambda _writer: uid)
        reader, writer = await asyncio.open_unix_connection(str(config.socket_path))
        writer.write(json.dumps(payload).encode() + b"\n")
        await writer.drain()
        response = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        return response

    async def scenario():
        server = await asyncio.start_unix_server(
            lambda reader, writer: bridge._serve_client(object(), config, reader, writer, inbound_monitor=monitor),
            path=str(config.socket_path),
        )
        async with server:
            assert (await call(request))["job"]["job_id"] == job["job_id"]
            denied = {"ok": False, "error": "job_control_permission_denied"}
            assert await call(request, uid=10002) == denied
            assert await call(request | {"lease": ""}) == denied
            assert await call(request | {"job_id": "foreign"}) == denied
            assert await call(request | {"operation": "send", "peer": "43"}) == denied
            assert await call(request | {"operation": "send", "peer": "42", "work_direct": True}) == denied
            assert await call(request | {"operation": "monitor_read", "event_id": "foreign"}) == denied
            for name in (
                "job_claim",
                "job_active",
                "job_client_control",
                "job_resolve",
                "job_status",
                "release_activate",
                "duty_set",
                "search",
                "notify_owner",
                "dialogs",
                "send_readback",
            ):
                assert await call(request | {"operation": name}) == denied
            assert (await call({"operation": "job_read", "job_id": job["job_id"]}, uid=0))["ok"]
            for name in ("read", "send", "send_document", "send_photo", "job_handoff", "job_result"):
                bridge._authorize_client_request(request | {"operation": name, "peer": "42"}, monitor)

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("name", ["status", "monitor_status", "job_status", "duty_set", "release_activate"])
def test_separate_profile_service_uid_only_reads_readiness(tmp_path, monkeypatch, name):
    from dataclasses import replace

    config, monitor = _runtime(tmp_path)
    config = replace(config, account="work", client_uid=10001)
    try:
        monkeypatch.setattr(bridge.os, "geteuid", lambda: 10000)
        for caller in (10000, 10001, 10002):
            monkeypatch.setattr(bridge, "_caller_uid", lambda _writer, caller=caller: caller)
            if name in {"status", "monitor_status"} and caller == 10000:
                assert bridge._authorize_rpc(None, config, {"operation": name}, monitor) is None
            else:
                with pytest.raises(bridge.BridgeError, match="permission_denied"):
                    bridge._authorize_rpc(None, config, {"operation": name}, monitor)
    finally:
        monitor.inbox.close()


@pytest.mark.parametrize("operation", ["monitor_read", "monitor_context", "monitor_target"])
@pytest.mark.parametrize("pause", ["before", "during"])
def test_separate_profile_rechecks_monitor_lease_after_transport(tmp_path, monkeypatch, operation, pause):
    from dataclasses import replace

    config, monitor = _runtime(tmp_path)
    config = replace(config, account="work", client_uid=10001)
    message = _message(100)
    monitor.record(message)
    job = _job(monitor)
    request = {"operation": operation, "job_id": job["job_id"], "lease": job["lease"], "event_id": job["event_ids"][0]}

    class PausingClient(Client):
        reads = 0

        async def get_messages(self, *args, **kwargs):
            self.reads += 1
            if self.reads == 1 and pause == "during":
                await asyncio.sleep(0)
                monitor.inbox.set_execution_paused(paused=True, expected_revision=1)
            return await super().get_messages(*args, **kwargs)

    client = PausingClient([message])

    async def call(uid):
        monkeypatch.setattr(bridge, "_caller_uid", lambda _writer: uid)
        reader, writer = await asyncio.open_unix_connection(str(config.socket_path))
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        response = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        return response

    async def scenario():
        if pause == "before":
            monitor.inbox.set_execution_paused(paused=True, expected_revision=1)
        server = await asyncio.start_unix_server(
            lambda reader, writer: bridge._serve_client(client, config, reader, writer, inbound_monitor=monitor),
            path=str(config.socket_path),
        )
        async with server:
            denied = await call(10001)
            assert denied == {"ok": False, "error": "inbox_execution_paused"}
            assert client.reads == int(pause == "during")
            assert (await call(0))["ok"]

    try:
        asyncio.run(scenario())
    finally:
        monitor.inbox.close()
