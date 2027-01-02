from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from autostop_manager.storage import StoreState
from autostop_manager.store_owner_api import OwnerCapability, _http_error
from autostop_manager.store_quote_conductor import (
    StoreQuoteConductor,
    StoreQuoteOwnerApi,
    _estimate_entries_contract_hash,
    assess_quote_evidence,
)


_SNAPSHOT_HASH = "b" * 64
_CONSENT_HASH = "c" * 64
_ENTRIES = [
    {
        "type": "position",
        "name": "part-one",
        "catalogNumber": "TEST-001",
        "manufacturer": "TEST",
        "quantity": 1,
        "delivery": "2 days",
        "sourcingProof": "other",
        "cost": "1300.00",
        "requestItemId": "item-1",
        "source": "original_request",
    }
]
_COVERAGE = [{"requestItemId": "item-1", "state": "OFFERED"}]
_EVIDENCE = {
    "fitment_confirmed": True,
    "catalog_number_confirmed": True,
    "availability_confirmed": True,
    "delivery_confirmed": True,
    "customer_price_confirmed": True,
    "warranty_confirmed": True,
    "offer_count": 2,
    "handoff_reasons": [],
}


def _quote_http_rejection(*, operation_id, route_suffix, status, code, mode):
    capability = OwnerCapability(
        operation_id=operation_id,
        method="POST",
        path_template=f"/api/v1/admin/quote-requests/{{quote_request_id}}/estimate-draft:{route_suffix}",
        risk="write",
        request_content_types=("application/json",),
        request_required=True,
        path_parameters=("quote_request_id",),
    )
    detail = {"code": code, "message": "Synthetic private Store message"}
    raw = json.dumps({"error": detail, "detail": detail}).encode()
    return _http_error(status, raw, is_write=mode == "apply", capability=capability)


class _QuoteGateway:
    def __init__(self, *, manual: bool = False, has_offers: bool = False) -> None:
        self.revision = "revision-1"
        self.status = "WAITING_FOR_QUOTE"
        self.converted_order_id: str | None = None
        self.has_offers = has_offers
        self.estimate: dict | None = None
        if manual:
            self.estimate = {
                "entries": deepcopy(_ENTRIES),
                "coverage": deepcopy(_COVERAGE),
                "provenance": "MANUAL",
                "publishedSnapshotHash": None,
            }
        self.calls: list[tuple[str, dict]] = []

    def _result(self) -> dict:
        return {
            "ok": True,
            "data": {
                "quoteRequestId": "quote-1",
                "revision": self.revision,
                "status": self.status,
                "convertedOrderId": self.converted_order_id,
                "convertedOrderStatus": "UNDER_REVIEW" if self.converted_order_id else None,
                "hasQuoteOffers": self.has_offers,
                "estimate": deepcopy(self.estimate),
            },
        }

    def get_estimate_draft(self, *, quote_request_id: str) -> dict:
        self.calls.append(("get", {"quote_request_id": quote_request_id}))
        return self._result()

    def replace_estimate_draft(self, **kwargs) -> dict:
        self.calls.append(("replace", deepcopy(kwargs)))
        if kwargs["mode"] == "apply":
            self.revision = f"revision-{int(self.revision.removeprefix('revision-')) + 1}"
            self.status = "WAITING_FOR_QUOTE"
            self.estimate = {
                # Mirror the owner API's canonical readback: browser-style
                # estimate fields are serialized as text and an offered
                # coverage row exposes an explicit null reason.
                "entries": [
                    {
                        **deepcopy(entry),
                        "quantity": str(entry.get("quantity") or ""),
                        "warranty": str(entry.get("warranty") or ""),
                    }
                    if entry.get("type") == "position"
                    else deepcopy(entry)
                    for entry in kwargs["entries"]
                ],
                "coverage": [
                    {
                        **deepcopy(item),
                        "clientReason": (
                            str(item.get("clientReason") or "") if item.get("state") == "DECLINED" else None
                        ),
                    }
                    for item in kwargs["coverage"]
                ],
                "provenance": "AUTOSTOP_MANAGER",
                "publishedSnapshotHash": None,
            }
        return {"ok": True, "summary": {"dry_run_proof": "a" * 64}}

    def submit_estimate(self, **kwargs) -> dict:
        self.calls.append(("submit", deepcopy(kwargs)))
        if kwargs["mode"] == "apply":
            self.revision = "revision-3"
            assert self.estimate is not None
            self.status = "WAITING_FOR_APPROVAL" if self.estimate["entries"] else "DECLINED"
            for entry in self.estimate["entries"]:
                if entry.get("type") == "position":
                    entry["warranty"] = "Configured Store warranty"
            self.estimate["publishedSnapshotHash"] = _SNAPSHOT_HASH
            self.estimate["publishedResponseHash"] = sha256(kwargs["customer_response"].strip().encode()).hexdigest()
        return {"ok": True, "summary": {"dry_run_proof": "d" * 64}}

    def reopen_estimate(self, **kwargs) -> dict:
        self.calls.append(("reopen", deepcopy(kwargs)))
        if kwargs["mode"] == "apply":
            self.revision = "revision-4"
            self.status = "WAITING_FOR_QUOTE"
            assert self.estimate is not None
            self.estimate["publishedSnapshotHash"] = None
            self.estimate["publishedResponseHash"] = None
        return {"ok": True, "summary": {"dry_run_proof": "e" * 64}}

    def confirm_estimate_order_from_telegram(self, **kwargs) -> dict:
        self.calls.append(("confirm", deepcopy(kwargs)))
        if kwargs["mode"] == "apply":
            self.revision = "revision-4"
            self.status = "APPROVED"
            self.converted_order_id = "order-1"
        return {
            "ok": True,
            "summary": {"dry_run_proof": "f" * 64},
            "data": {"orderStatus": "WAITING_FOR_PAYMENT"},
        }


def _conductor(
    tmp_path,
    gateway: _QuoteGateway | None = None,
) -> tuple[StoreQuoteConductor, _QuoteGateway, StoreState]:
    fake = gateway or _QuoteGateway()
    store = StoreState(tmp_path / "manager.sqlite3")
    return (
        StoreQuoteConductor(
            store=store,
            gateway=fake,
        ),
        fake,
        store,
    )


def _start(conductor: StoreQuoteConductor) -> dict:
    result = conductor.execute(
        operation="start",
        quote_request_id="quote-1",
        idempotency_key="quote-start-001",
        correlation_id="quote-correlation-001",
    )
    assert result["ok"] is True
    return result


def _evidence_ready(conductor: StoreQuoteConductor) -> dict:
    started = _start(conductor)
    result = conductor.execute(
        operation="evidence",
        quote_request_id="quote-1",
        run_id=started["run_id"],
        expected_state_version=started["summary"]["state_version"],
        evidence=deepcopy(_EVIDENCE),
    )
    assert result["ok"] is True
    assert result["summary"]["phase"] == "evidence_ready"
    return result


def _replace_draft(conductor, entries):
    ready = _evidence_ready(conductor)
    return conductor.execute(
        operation="draft",
        quote_request_id="quote-1",
        run_id=ready["run_id"],
        expected_state_version=ready["summary"]["state_version"],
        expected_revision="revision-1",
        idempotency_key="quote-draft-001",
        correlation_id="quote-correlation-001",
        entries=entries,
        coverage=deepcopy(_COVERAGE),
    )


def _draft_saved(conductor: StoreQuoteConductor) -> dict:
    result = _replace_draft(conductor, deepcopy(_ENTRIES))
    assert result["ok"] is True
    assert result["summary"]["phase"] == "draft_saved"
    return result


@pytest.mark.parametrize(
    ("cost", "expected", "comment", "rendered"),
    [
        (" 1300.99 ", "1300.99", " A & B ", "A &amp; B"),
        ("0001300.20", "1300.20", '5W<40 "A"', "5W&lt;40 &quot;A&quot;"),
        ("0000.01", "0.01", "<div><b>A</b><br/><i>B</i></div>", "<p><strong>A</strong><br><em>B</em></p>"),
        ("1300", "1300", "<p>&lt;A&gt; &amp; B</p>", "<p>&lt;A&gt; &amp; B</p>"),
        ("0009.5", "9.5", "<U>Тест</U><hr />", "<u>Тест</u><hr>"),
    ],
)
def test_conductor_prepares_exact_store_values_for_both_writes(tmp_path, cost, expected, comment, rendered):
    conductor, gateway, _store = _conductor(tmp_path)
    entries = [{**_ENTRIES[0], "cost": cost}, {"type": "comment", "html": comment}]
    original = deepcopy(entries)
    result = _replace_draft(conductor, entries)
    assert result["ok"] and result["summary"]["phase"] == "draft_saved"
    assert entries == original
    writes = [request for method, request in gateway.calls if method == "replace"]
    assert [request["mode"] for request in writes] == ["dry_run", "apply"]
    assert (
        writes[0]["entries"]
        == writes[1]["entries"]
        == [
            {**_ENTRIES[0], "cost": expected},
            {"type": "comment", "html": rendered},
        ]
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quantity", True),
        ("quantity", "2.0"),
        ("cost", "1e3"),
        ("cost", "1_300.00"),
        ("cost", "1300.000"),
        ("confirmedPurchasePrice", "1e3"),
        ("delivery", "  "),
        ("html", '<a href="/demo">Деталь</a>'),
        ("html", "<b title='description'>part</b>"),
        ("html", "<!-- hidden -->"),
        ("html", "&" * 2001),
        ("html", 123),
    ],
)
def test_conductor_blocks_ambiguous_draft_before_store_write(tmp_path, field, value):
    conductor, gateway, _store = _conductor(tmp_path)
    entries = deepcopy(_ENTRIES)
    if field == "html":
        entries.append({"type": "comment", "html": value})
    else:
        entries[0][field] = value
    result = _replace_draft(conductor, entries)
    assert not result["ok"] and result["summary"]["error_code"] == "store_quote_conductor_estimate_draft_invalid"
    assert all(method != "replace" for method, _ in gateway.calls)


@pytest.mark.parametrize(
    ("row", "field", "changed"),
    [(0, "cost", "1300.21"), (0, "quantity", "2"), (0, "delivery", "5 days"), (1, "html", "A &amp; C")],
)
def test_conductor_rejects_changed_store_values_after_preparation(tmp_path, monkeypatch, row, field, changed):
    conductor, gateway, _store = _conductor(tmp_path)
    replace = gateway.replace_estimate_draft

    def different(**kwargs):
        result = replace(**kwargs)
        if kwargs["mode"] == "apply":
            gateway.estimate["entries"][row][field] = changed
        return result

    monkeypatch.setattr(gateway, "replace_estimate_draft", different)
    result = _replace_draft(conductor, [{**_ENTRIES[0], "cost": " 001300.20 "}, {"type": "comment", "html": "A & B"}])
    assert not result["ok"] and result["summary"]["error_code"] == "store_quote_conductor_readback_mismatch"
    assert sum(method == "replace" and request["mode"] == "apply" for method, request in gateway.calls) == 1


def _published(conductor: StoreQuoteConductor) -> dict:
    drafted = _draft_saved(conductor)
    result = conductor.execute(
        operation="publish",
        quote_request_id="quote-1",
        run_id=drafted["run_id"],
        expected_state_version=drafted["summary"]["state_version"],
        expected_revision="revision-2",
        idempotency_key="quote-publish-001",
        correlation_id="quote-correlation-001",
        customer_response="client-visible response",
    )
    assert result["ok"] is True
    assert result["summary"]["phase"] == "published"
    return result


@pytest.mark.parametrize(
    ("operation", "prepare", "method", "intervening"),
    [
        ("draft", _evidence_ready, "replace_estimate_draft", "evidence"),
        ("publish", _draft_saved, "submit_estimate", "decline"),
        ("publish", _draft_saved, "submit_estimate", "evidence"),
        ("reopen", _published, "reopen_estimate", "handoff"),
        ("order", _published, "confirm_estimate_order_from_telegram", "handoff"),
    ],
)
def test_conductor_rechecks_ledger_after_dry_run(tmp_path, monkeypatch, operation, prepare, method, intervening):
    conductor, gateway, store = _conductor(tmp_path)
    second, _, _ = _conductor(tmp_path, gateway)
    ready = prepare(conductor)
    scope = {
        "run_id": ready["run_id"],
        "quote_request_id": "quote-1",
        "expected_state_version": ready["summary"]["state_version"],
    }
    original = getattr(gateway, method)
    calls = []
    updated = None

    def intervened(**kwargs):
        nonlocal updated
        calls.append(kwargs["mode"])
        result = original(**kwargs)
        if kwargs["mode"] == "dry_run":
            assert second.execute(operation=intervening, **scope, evidence=deepcopy(_EVIDENCE))["ok"]
            updated = store.get_manager_run(ready["run_id"])
        return result

    monkeypatch.setattr(gateway, method, intervened)
    result = conductor.execute(
        operation=operation,
        **scope,
        expected_revision=gateway.revision,
        idempotency_key="quote-review-001",
        correlation_id="quote-correlation-001",
        entries=deepcopy(_ENTRIES),
        coverage=deepcopy(_COVERAGE),
        customer_response="client-visible response",
        published_snapshot_hash=_SNAPSHOT_HASH,
        consent_context_hash=_CONSENT_HASH,
    )
    assert calls == ["dry_run"]
    assert result["ok"] is False
    assert result["status"] == "conflict"
    assert store.get_manager_run(ready["run_id"]) == updated
    assert gateway.converted_order_id is None


@pytest.mark.parametrize("interleave", ["before_decline", "after_decline", "after_verify", "before_complete"])
def test_decline_cannot_claim_a_concurrent_handoff(tmp_path, monkeypatch, interleave):
    conductor, gateway, store = _conductor(tmp_path)
    second, _, _ = _conductor(tmp_path, gateway)
    ready = _evidence_ready(conductor)
    scope = {"run_id": ready["run_id"], "quote_request_id": "quote-1"}
    checkpoint = StoreState.checkpoint_store_quote_conductor_run
    transition = StoreState.transition_store_quote_conductor_run
    handed_off = None

    def handoff(version):
        nonlocal handed_off
        assert second.execute(operation="handoff", **scope, expected_state_version=version)["ok"]
        handed_off = store.get_manager_run(ready["run_id"])

    def save(self, run_id, **kwargs):
        if self is store and interleave == "before_decline":
            handoff(kwargs["expected_state_version"])
        result = checkpoint(self, run_id, **kwargs)
        if self is store and interleave == "after_decline":
            handoff(result["state_version"])
        return result

    def move(self, run_id, **kwargs):
        if self is store and interleave == "before_complete" and kwargs["status"] == "completed":
            handoff(kwargs["expected_state_version"])
        result = transition(self, run_id, **kwargs)
        if self is store and interleave == "after_verify" and kwargs["status"] == "verifying":
            handoff(result["state_version"])
        return result

    monkeypatch.setattr(StoreState, "checkpoint_store_quote_conductor_run", save)
    monkeypatch.setattr(StoreState, "transition_store_quote_conductor_run", move)
    result = conductor.execute(operation="decline", **scope, expected_state_version=ready["summary"]["state_version"])
    assert result["ok"] is False
    assert result["format"] == "agent_envelope_v2"
    assert result["status"] == "conflict"
    assert result["warnings"] == ["workflow_state_conflict"]
    assert store.get_manager_run(ready["run_id"]) == handed_off
    assert handed_off["item"]["checkpoint"]["phase"] == "handoff"
    assert all(name == "get" for name, _ in gateway.calls)


def test_confirmed_publish_keeps_readback_but_reports_a_later_handoff(tmp_path, monkeypatch):
    conductor, gateway, store = _conductor(tmp_path)
    second, _, _ = _conductor(tmp_path, gateway)
    saved = _draft_saved(conductor)
    scope = {"quote_request_id": "quote-1", "run_id": saved["run_id"]}
    checkpoint = StoreState.checkpoint_store_quote_conductor_run

    def handoff_after_publish(self, run_id, **kwargs):
        result = checkpoint(self, run_id, **kwargs)
        if self is store and kwargs["checkpoint"]["phase"] == "published":
            assert second.execute(operation="handoff", **scope, expected_state_version=result["state_version"])["ok"]
        return result

    monkeypatch.setattr(StoreState, "checkpoint_store_quote_conductor_run", handoff_after_publish)
    result = conductor.execute(
        operation="publish",
        **scope,
        expected_state_version=saved["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-publish-handoff",
        correlation_id="quote-correlation-001",
        customer_response="client-visible response",
    )
    assert result["ok"] is False
    assert result["status"] == "conflict"
    assert result["summary"]["phase"] == "handoff"
    assert result["verification"]["readback_verified"] is True
    assert result["next_actions"] == ["human_review_required"]
    assert [args["mode"] for name, args in gateway.calls if name == "submit"] == ["dry_run", "apply"]


def test_unconfirmed_publish_cannot_suggest_retry_after_concurrent_evidence(tmp_path, monkeypatch):
    conductor, gateway, store = _conductor(tmp_path)
    second, _, _ = _conductor(tmp_path, gateway)
    saved = _draft_saved(conductor)
    scope = {"quote_request_id": "quote-1", "run_id": saved["run_id"]}
    original = gateway.submit_estimate

    def lost_reply(**kwargs):
        if kwargs["mode"] == "dry_run":
            return original(**kwargs)
        assert second.execute(
            operation="evidence",
            **scope,
            expected_state_version=saved["summary"]["state_version"],
            evidence={**_EVIDENCE, "offer_count": 7},
        )["ok"]
        return {"ok": False, "meta": {"outcome_uncertain": True, "readback_required": True}}

    monkeypatch.setattr(gateway, "submit_estimate", lost_reply)
    result = conductor.execute(
        operation="publish",
        **scope,
        expected_state_version=saved["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-publish-uncertain",
        correlation_id="quote-correlation-001",
        customer_response="client-visible response",
    )
    assert result["ok"] is False
    for reply in (result, conductor.execute(operation="status", **scope)):
        assert reply["status"] == "compensating"
        assert reply["next_actions"] == ["human_review_required"]
    assert store.get_manager_run(saved["run_id"])["item"]["checkpoint"]["counts"]["offers"] == 7
    blocked = conductor.execute(
        operation="evidence",
        **scope,
        expected_state_version=result["summary"]["state_version"],
        evidence=deepcopy(_EVIDENCE),
    )
    assert blocked["ok"] is False
    assert blocked["next_actions"] == ["human_review_required"]


def test_conductor_uses_separate_keys_for_preview_and_apply(tmp_path):
    conductor, gateway, _store = _conductor(tmp_path)
    drafted = _draft_saved(conductor)
    customer_response = " \t" + ("Я" * 247) + "\n" + ("Ю" * 248) + "\r\n"
    assert len(customer_response) == 500
    request = {
        "operation": "publish",
        "quote_request_id": "quote-1",
        "run_id": drafted["run_id"],
        "expected_state_version": drafted["summary"]["state_version"],
        "expected_revision": "revision-2",
        "correlation_id": "quote-correlation-001",
        "customer_response": customer_response,
    }

    preview = conductor.execute(**request, mode="dry_run", idempotency_key="quote-preview-001")
    assert preview["ok"] and preview["status"] == "planned"
    assert gateway.status == "WAITING_FOR_QUOTE"
    applied = conductor.execute(**request, mode="apply", idempotency_key="quote-publish-001")
    assert applied["ok"] and applied["summary"]["phase"] == "published"
    calls = [kwargs for name, kwargs in gateway.calls if name == "submit"]
    assert [(call["mode"], call["idempotency_key"]) for call in calls] == [
        ("dry_run", "quote-preview-001.dry"),
        ("dry_run", "quote-publish-001.dry"),
        ("apply", "quote-publish-001"),
    ]
    assert {call["correlation_id"] for call in calls} == {request["correlation_id"]}
    assert {call["customer_response"] for call in calls} == {customer_response}


@pytest.mark.parametrize("customer_response", [" \t\n", ("Я" * 500) + "\n"])
def test_conductor_rejects_invalid_response_before_store_request(tmp_path, customer_response):
    conductor, gateway, _store = _conductor(tmp_path)
    drafted = _draft_saved(conductor)
    gateway.calls.clear()
    result = conductor.execute(
        operation="publish",
        quote_request_id="quote-1",
        run_id=drafted["run_id"],
        expected_state_version=drafted["summary"]["state_version"],
        expected_revision="revision-2",
        idempotency_key="quote-publish-001",
        correlation_id="quote-correlation-001",
        customer_response=customer_response,
    )
    assert result["summary"]["error_code"] == "store_quote_conductor_publish_input_invalid"
    assert gateway.calls == []


def test_conductor_stops_before_apply_on_dry_run_revision_conflict(tmp_path, monkeypatch):
    conductor, gateway, _store = _conductor(tmp_path)
    drafted = _draft_saved(conductor)
    calls = []

    def submit_estimate(**kwargs):
        calls.append(kwargs["mode"])
        return {
            "ok": False,
            "status": "conflict",
            "error": {"code": "store_owner_expected_revision_stale"},
        }

    monkeypatch.setattr(gateway, "submit_estimate", submit_estimate)
    result = conductor.execute(
        operation="publish",
        quote_request_id="quote-1",
        run_id=drafted["run_id"],
        expected_state_version=drafted["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-publish-stale-001",
        correlation_id="quote-correlation-001",
        customer_response="client-visible response",
    )

    assert result["status"] == "conflict"
    assert result["summary"]["error_code"] == "store_owner_expected_revision_stale"
    assert result["summary"]["phase"] == drafted["summary"]["phase"]
    assert calls == ["dry_run"]


@pytest.mark.parametrize(
    ("operation", "code", "action"),
    [
        ("publish", "QUOTE_ESTIMATE_DELIVERY_EXPIRED", "refresh_evidence_and_replace_estimate"),
        ("order", "QUOTE_ESTIMATE_DELIVERY_EXPIRED", "reopen_estimate"),
        ("publish", "QUOTE_SERVICE_WARRANTY_UNCONFIGURED", "human_review_required"),
    ],
)
@pytest.mark.parametrize(("failure_mode", "revision_changed"), [("dry_run", False), ("apply", False), ("apply", True)])
def test_quote_http_rejection_requires_unchanged_readback(
    tmp_path, monkeypatch, failure_mode, revision_changed, operation, code, action
):
    conductor, gateway, _store = _conductor(tmp_path)
    published = operation == "order"
    ready = _published(conductor) if published else _draft_saved(conductor)
    method = "confirm_estimate_order_from_telegram" if published else "submit_estimate"

    calls = []

    def rejected(**kwargs):
        calls.append(kwargs["mode"])
        if kwargs["mode"] == failure_mode:
            if revision_changed:
                gateway.revision = "concurrent-revision"
            return _quote_http_rejection(
                operation_id=method,
                route_suffix="confirm-telegram" if published else "submit",
                status=409,
                code=code,
                mode=kwargs["mode"],
            )
        assert kwargs["mode"] == "dry_run"
        return {"ok": True, "summary": {"dry_run_proof": "d" * 64}}

    monkeypatch.setattr(gateway, method, rejected)
    response = conductor.execute(
        operation=operation,
        quote_request_id="quote-1",
        run_id=ready["run_id"],
        expected_state_version=ready["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-delivery-rejection-test",
        correlation_id="quote-correlation-001",
        customer_response="client-visible response",
        published_snapshot_hash=_SNAPSHOT_HASH,
        consent_context_hash="e" * 64,
    )
    if revision_changed:
        assert response["status"] == "compensating"
        assert response["summary"]["error_code"] == "store_quote_conductor_readback_mismatch"
    else:
        assert response["status"] == "conflict"
        assert response["summary"]["error_code"] == code
        assert response["summary"]["phase"] == ready["summary"]["phase"]
        assert response["next_actions"] == [action]
    assert calls == (["dry_run"] if failure_mode == "dry_run" else ["dry_run", "apply"])
    assert "Synthetic private" not in json.dumps(response)
    assert gateway.converted_order_id is None


def test_conductor_runs_verified_estimate_to_one_order_under_review_without_ledger_pii(tmp_path):
    conductor, gateway, store = _conductor(tmp_path)
    published = _published(conductor)

    ordered = conductor.execute(
        operation="order",
        quote_request_id="quote-1",
        run_id=published["run_id"],
        expected_state_version=published["summary"]["state_version"],
        expected_revision="revision-3",
        idempotency_key="quote-order-001",
        correlation_id="quote-correlation-001",
        consent_context_hash=_CONSENT_HASH,
        published_snapshot_hash=_SNAPSHOT_HASH,
    )
    assert ordered["ok"] is True
    assert ordered["summary"]["phase"] == "order_under_review"
    assert ordered["next_actions"] == ["verify_exact_order_fulfillment_and_payment_status"]
    assert ordered["summary"]["technical_review"] == {
        "route_version": "store_quote_conductor_v1",
        "outcome": "order_under_review",
        "failure_class": "none",
        "offers": 2,
        "entries": 1,
        "coverage": 1,
    }
    assert [name for name, _ in gateway.calls].count("confirm") == 2
    assert gateway.status == "APPROVED"
    declined = conductor.execute(
        operation="decline",
        quote_request_id="quote-1",
        run_id=ordered["run_id"],
        expected_state_version=ordered["summary"]["state_version"],
    )
    assert not declined["ok"] and declined["summary"]["phase"] == "order_under_review"

    persisted = store.get_manager_run(ordered["run_id"], include_events=True, include_external_steps=True)
    serialized = json.dumps(persisted, ensure_ascii=False)
    assert "part-one" not in serialized
    assert "1300.00" not in serialized
    assert "client-visible response" not in serialized
    assert "quote-1" not in serialized


def test_conductor_accepts_owner_canonical_draft_and_store_owned_warranty(tmp_path):
    conductor, gateway, store = _conductor(tmp_path)

    published = _published(conductor)

    assert published["ok"] is True
    assert published["summary"]["phase"] == "published"
    assert gateway.estimate is not None
    assert gateway.estimate["entries"][0]["quantity"] == "1"
    assert gateway.estimate["entries"][0]["warranty"] == "Configured Store warranty"
    assert gateway.estimate["coverage"][0]["clientReason"] is None

    persisted = store.get_manager_run(published["run_id"], include_events=False, include_external_steps=True)
    assert persisted["item"]["status"] == "executing"
    assert persisted["item"]["checkpoint"]["phase"] == "published"


def test_estimate_consent_binds_supplier_deadline_across_owner_readback():
    entries = deepcopy(_ENTRIES)
    entries[0]["deliveryValidUntil"] = "2026-12-05T00:45:00+07:00"
    readback = deepcopy(entries)
    readback[0]["deliveryValidUntil"] = "2026-12-04T17:45:00+00:00"
    assert _estimate_entries_contract_hash(entries) == _estimate_entries_contract_hash(readback)

    readback[0]["deliveryValidUntil"] = "2026-12-04T17:50:00+00:00"
    assert _estimate_entries_contract_hash(entries) != _estimate_entries_contract_hash(readback)
    assert _estimate_entries_contract_hash(entries) != _estimate_entries_contract_hash(_ENTRIES)


def test_estimate_hash_binds_store_proof_without_requiring_deadline_to_be_transcribed():
    entries = deepcopy(_ENTRIES)
    entries[0]["sourcingProof"] = "berg.synthetic." + "a" * 64
    readback = deepcopy(entries)
    readback[0]["deliveryValidUntil"] = "2026-12-04T17:45:00+00:00"
    assert _estimate_entries_contract_hash(entries) == _estimate_entries_contract_hash(readback)
    readback[0]["sourcingProof"] = "berg.synthetic." + "b" * 64
    assert _estimate_entries_contract_hash(entries) != _estimate_entries_contract_hash(readback)


def test_replacing_a_saved_draft_requires_renewed_evidence(tmp_path):
    conductor, gateway, _store = _conductor(tmp_path)
    saved = _draft_saved(conductor)
    scope = {"run_id": saved["run_id"], "quote_request_id": "quote-1"}
    version = saved["summary"]["state_version"]
    replacement = {
        "expected_revision": gateway.revision,
        "idempotency_key": "quote-replacement-001",
        "correlation_id": "quote-correlation-001",
        "entries": deepcopy(_ENTRIES),
        "coverage": deepcopy(_COVERAGE),
    }

    blocked = conductor.execute(operation="draft", **scope, expected_state_version=version, **replacement)
    assert blocked["summary"]["error_code"] == "store_quote_conductor_draft_phase_invalid"

    renewed = conductor.execute(
        operation="evidence", **scope, expected_state_version=version, evidence=deepcopy(_EVIDENCE)
    )
    assert renewed["summary"]["phase"] == "evidence_ready", renewed
    version = renewed["summary"]["state_version"]
    without_source = deepcopy(replacement)
    without_source["entries"][0].pop("sourcingProof")
    rejected = conductor.execute(operation="draft", **scope, expected_state_version=version, **without_source)
    assert rejected["summary"]["error_code"] == "store_quote_conductor_sourcing_proof_required"

    saved_again = conductor.execute(operation="draft", **scope, expected_state_version=version, **replacement)
    assert saved_again["summary"]["phase"] == "draft_saved", saved_again
    assert gateway.revision != replacement["expected_revision"]


@pytest.mark.parametrize("lost_reply", [False, True])
def test_conductor_cannot_verify_replacement_from_the_existing_draft(tmp_path, monkeypatch, lost_reply):
    conductor, gateway, store = _conductor(tmp_path)
    gateway.replace_estimate_draft(mode="apply", entries=deepcopy(_ENTRIES), coverage=deepcopy(_COVERAGE))
    ready = _evidence_ready(conductor)
    gateway.calls.clear()
    replace = gateway.replace_estimate_draft

    def unchanged(**kwargs):
        if kwargs["mode"] == "dry_run":
            return replace(**kwargs)
        gateway.calls.append(("replace", deepcopy(kwargs)))
        if lost_reply:
            return {"ok": False, "meta": {"outcome_uncertain": True, "readback_required": True}}
        return {"ok": True}

    monkeypatch.setattr(gateway, "replace_estimate_draft", unchanged)
    request = {
        "operation": "draft",
        "quote_request_id": "quote-1",
        "run_id": ready["run_id"],
        "expected_state_version": ready["summary"]["state_version"],
        "expected_revision": gateway.revision,
        "idempotency_key": "draft-replace-unchanged",
        "correlation_id": "quote-correlation-001",
        "entries": deepcopy(_ENTRIES),
        "coverage": deepcopy(_COVERAGE),
    }
    result = conductor.execute(**request)
    assert result["ok"] is False
    assert result["status"] == "compensating"
    assert result["summary"]["error_code"] == "store_quote_conductor_readback_mismatch"
    assert not result["verification"].get("readback_verified")
    assert "publish_estimate" not in result["next_actions"]
    current = store.get_manager_run(ready["run_id"])["item"]
    assert current["checkpoint"]["phase"] == "compensating"
    request["expected_state_version"] = current["state_version"]
    assert conductor.execute(**request)["ok"] is False
    assert [args["mode"] for name, args in gateway.calls if name == "replace"] == ["dry_run", "apply"]


@pytest.mark.parametrize("failure_mode", ["dry_run", "apply"])
def test_rejected_draft_can_only_retry_after_updating_evidence(tmp_path, monkeypatch, failure_mode):
    conductor, gateway, store = _conductor(tmp_path)
    ready = _evidence_ready(conductor)
    replace = gateway.replace_estimate_draft
    stale = True

    def guarded_replace(**kwargs):
        if stale and kwargs["mode"] == failure_mode:
            return _quote_http_rejection(
                operation_id="replace_estimate_draft",
                route_suffix="replace",
                status=409,
                code="QUOTE_ESTIMATE_SOURCING_CHANGED",
                mode=kwargs["mode"],
            )
        return replace(**kwargs)

    monkeypatch.setattr(gateway, "replace_estimate_draft", guarded_replace)
    scope = {"run_id": ready["run_id"], "quote_request_id": "quote-1"}
    request = {
        **scope,
        "operation": "draft",
        "expected_revision": gateway.revision,
        "correlation_id": "quote-correlation-001",
        "entries": deepcopy(_ENTRIES),
        "coverage": deepcopy(_COVERAGE),
    }
    rejected = conductor.execute(
        **request, expected_state_version=ready["summary"]["state_version"], idempotency_key="draft-old-evidence"
    )
    assert rejected["summary"]["error_code"] == "QUOTE_ESTIMATE_SOURCING_CHANGED"
    assert rejected["summary"]["phase"] == "revision_needed"
    assert rejected["next_actions"] == ["refresh_evidence_and_replace_estimate"]
    checkpoint = store.get_manager_run(ready["run_id"])["item"]["checkpoint"]
    assert "evidence_hash" not in checkpoint

    stale = False
    blocked = conductor.execute(
        **request, expected_state_version=rejected["summary"]["state_version"], idempotency_key="draft-retry-too-soon"
    )
    assert blocked["summary"]["error_code"] == "store_quote_conductor_draft_phase_invalid"
    refreshed = conductor.execute(
        operation="evidence",
        **scope,
        expected_state_version=rejected["summary"]["state_version"],
        evidence={**_EVIDENCE, "offer_count": 3},
    )
    assert refreshed["summary"]["phase"] == "evidence_ready", refreshed
    saved = conductor.execute(
        **request, expected_state_version=refreshed["summary"]["state_version"], idempotency_key="draft-new-evidence"
    )
    assert saved["ok"] is True
    assert saved["summary"]["phase"] == "draft_saved"
    checkpoint = store.get_manager_run(ready["run_id"])["item"]["checkpoint"]
    assert checkpoint["counts"]["offers"] == 3


@pytest.mark.parametrize("observed_response", ["exact", "other", "legacy"])
def test_uncertain_publication_requires_matching_customer_response(tmp_path, monkeypatch, observed_response):
    conductor, gateway, _store = _conductor(tmp_path)
    saved = _draft_saved(conductor)
    submit = gateway.submit_estimate
    expected_response = "Деталь можно забрать 5 декабря 2026 года до 14:00."

    def interrupted_submit(**kwargs):
        if kwargs["mode"] == "dry_run":
            return submit(**kwargs)
        if observed_response == "other":
            kwargs["customer_response"] = "Деталь можно забрать 7 декабря 2026 года до 17:00."
        submit(**kwargs)
        if observed_response == "legacy":
            del gateway.estimate["publishedResponseHash"]
        return {"ok": False, "meta": {"outcome_uncertain": True, "readback_required": True}}

    monkeypatch.setattr(gateway, "submit_estimate", interrupted_submit)
    result = conductor.execute(
        operation="publish",
        quote_request_id="quote-1",
        run_id=saved["run_id"],
        expected_state_version=saved["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-verify-response",
        correlation_id="quote-correlation-001",
        customer_response=expected_response,
    )
    assert result["ok"] is (observed_response == "exact"), result
    if observed_response == "exact":
        assert result["summary"]["readback_verified"] is True
    else:
        assert result["status"] == "compensating"
        assert result["summary"]["error_code"] == "store_quote_conductor_readback_mismatch"
    assert [args["mode"] for name, args in gateway.calls if name == "submit"] == ["dry_run", "apply"]


@pytest.mark.parametrize("readback_available", [True, False])
def test_conductor_reconciles_uncertain_write_without_repeating_it(tmp_path, monkeypatch, readback_available):
    conductor, gateway, _store = _conductor(tmp_path)
    ready = _evidence_ready(conductor)
    replace = gateway.replace_estimate_draft

    def interrupted_replace(**kwargs):
        result = replace(**kwargs)
        if kwargs["mode"] == "apply":
            if not readback_available:
                monkeypatch.setattr(gateway, "get_estimate_draft", lambda **_: {"ok": False})
            return {"ok": False, "meta": {"outcome_uncertain": True, "readback_required": True}}
        return result

    monkeypatch.setattr(gateway, "replace_estimate_draft", interrupted_replace)
    request = {
        "operation": "draft",
        "quote_request_id": "quote-1",
        "run_id": ready["run_id"],
        "expected_state_version": ready["summary"]["state_version"],
        "expected_revision": "revision-1",
        "idempotency_key": "quote-draft-001",
        "correlation_id": "quote-correlation-001",
        "entries": deepcopy(_ENTRIES),
        "coverage": deepcopy(_COVERAGE),
    }
    result = conductor.execute(**request)
    assert result["ok"] is readback_available
    assert result["summary"]["phase"] == ("draft_saved" if readback_available else "compensating")
    assert gateway.estimate is not None
    assert gateway.estimate["entries"][0]["catalogNumber"] == "TEST-001"
    assert gateway.status == "WAITING_FOR_QUOTE"
    assert gateway.converted_order_id is None
    # The old revision cannot be dispatched again, including with fresh ledger state.
    request["expected_state_version"] = result["summary"]["state_version"]
    assert conductor.execute(**request)["ok"] is False
    assert [args["mode"] for name, args in gateway.calls if name == "replace"] == ["dry_run", "apply"]


@pytest.mark.parametrize(
    ("operation", "unexpected"),
    [
        ("draft", "published"),
        ("draft", "ordered"),
        ("publish", "ordered"),
        ("publish", "coverage"),
        ("reopen", "ordered"),
        ("reopen", "entries"),
        ("reopen", "coverage"),
    ],
)
def test_conductor_rejects_unrequested_readback_changes(tmp_path, monkeypatch, operation, unexpected):
    conductor, gateway, _store = _conductor(tmp_path)
    ready = {"draft": _evidence_ready, "publish": _draft_saved, "reopen": _published}[operation](conductor)
    method = {"draft": "replace_estimate_draft", "publish": "submit_estimate", "reopen": "reopen_estimate"}[operation]
    original = getattr(gateway, method)

    def changed(**kwargs):
        result = original(**kwargs)
        if kwargs["mode"] == "apply":
            if unexpected == "published":
                gateway.status = "WAITING_FOR_APPROVAL"
                gateway.estimate["publishedSnapshotHash"] = _SNAPSHOT_HASH
            elif unexpected == "ordered":
                gateway.converted_order_id = "unexpected-order"
            else:
                gateway.estimate[unexpected] = []
        return result

    monkeypatch.setattr(gateway, method, changed)
    result = conductor.execute(
        operation=operation,
        quote_request_id="quote-1",
        run_id=ready["run_id"],
        expected_state_version=ready["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-write-anomaly",
        correlation_id="quote-correlation-001",
        entries=deepcopy(_ENTRIES),
        coverage=deepcopy(_COVERAGE),
        customer_response="client-visible response",
    )
    assert result["ok"] is False
    assert (
        result["summary"]["phase"]
        != {"draft": "draft_saved", "publish": "published", "reopen": "revision_needed"}[operation]
    )


def test_conductor_reopen_requires_full_guard_and_verified_readback(tmp_path):
    conductor, gateway, _ = _conductor(tmp_path)
    published = _published(conductor)

    missing_state_guard = conductor.execute(
        operation="reopen",
        quote_request_id="quote-1",
        run_id=published["run_id"],
        expected_revision="revision-3",
        idempotency_key="quote-reopen-001",
        correlation_id="quote-correlation-001",
    )
    assert missing_state_guard["ok"] is False
    assert "workflow_state_conflict" in missing_state_guard["warnings"]
    assert [name for name, _ in gateway.calls].count("reopen") == 0

    reopened = conductor.execute(
        operation="reopen",
        quote_request_id="quote-1",
        run_id=published["run_id"],
        expected_state_version=published["summary"]["state_version"],
        expected_revision="revision-3",
        idempotency_key="quote-reopen-001",
        correlation_id="quote-correlation-001",
    )

    assert reopened["ok"] is True
    assert reopened["summary"]["phase"] == "revision_needed"
    assert reopened["summary"]["readback_verified"] is True
    reopen_calls = [payload for name, payload in gateway.calls if name == "reopen"]
    assert len(reopen_calls) == 2
    assert [call["mode"] for call in reopen_calls] == ["dry_run", "apply"]
    assert all(call["expected_revision"] == "revision-3" for call in reopen_calls)
    assert all(call["correlation_id"] == "quote-correlation-001" for call in reopen_calls)
    assert reopen_calls[0]["idempotency_key"] != "quote-reopen-001"
    assert reopen_calls[1]["idempotency_key"] == "quote-reopen-001"
    assert reopen_calls[1]["dry_run_proof"] == "e" * 64


def test_conductor_deduplicates_one_active_quote_run_and_rejects_stale_state(tmp_path):
    conductor, _, _ = _conductor(tmp_path)
    started = _start(conductor)
    duplicate = conductor.execute(
        operation="start",
        quote_request_id="quote-1",
        idempotency_key="quote-start-002",
        correlation_id="quote-correlation-002",
    )
    assert duplicate["ok"] is True
    assert duplicate["run_id"] == started["run_id"]
    assert duplicate["summary"]["active_target_deduplicated"] is True

    stale = conductor.execute(
        operation="evidence",
        quote_request_id="quote-1",
        run_id=started["run_id"],
        expected_state_version=started["summary"]["state_version"] - 1,
        evidence=deepcopy(_EVIDENCE),
    )
    assert stale["ok"] is False
    assert "workflow_state_conflict" in stale["warnings"]


@pytest.mark.parametrize("phase", ["new", "evidence_ready", "declined", "handoff"])
def test_conductor_replayed_start_preserves_existing_run(tmp_path, phase):
    conductor, gateway, store = _conductor(tmp_path, _QuoteGateway(manual=phase == "handoff"))
    current = _evidence_ready(conductor) if phase == "evidence_ready" else _start(conductor)
    if phase == "declined":
        current = conductor.execute(
            operation="decline",
            quote_request_id="quote-1",
            run_id=current["run_id"],
            expected_state_version=current["summary"]["state_version"],
        )
        assert current["ok"] is True
    before = store.get_manager_run(current["run_id"])

    replay = _start(conductor)

    assert replay["run_id"] == current["run_id"]
    assert replay["status"] == before["item"]["status"]
    assert replay["summary"]["phase"] == phase
    assert replay["summary"]["deduplicated"] is True
    assert store.get_manager_run(current["run_id"]) == before
    assert all(name == "get" for name, _ in gateway.calls)
    if phase == "evidence_ready":
        drafted = conductor.execute(
            operation="draft",
            quote_request_id="quote-1",
            run_id=current["run_id"],
            expected_state_version=current["summary"]["state_version"],
            expected_revision="revision-1",
            idempotency_key="quote-draft-001",
            correlation_id="quote-correlation-001",
            entries=deepcopy(_ENTRIES),
            coverage=deepcopy(_COVERAGE),
        )
        assert drafted["ok"] is True
        assert drafted["summary"]["phase"] == "draft_saved"


def test_conductor_active_target_start_preserves_advanced_run(tmp_path):
    conductor, gateway, store = _conductor(tmp_path)
    current = _draft_saved(conductor)
    before = store.get_manager_run(current["run_id"])
    gateway.calls.clear()

    replay = conductor.execute(
        operation="start",
        quote_request_id="quote-1",
        idempotency_key="quote-start-002",
        correlation_id="quote-correlation-002",
    )

    assert replay["ok"] is True
    assert replay["run_id"] == current["run_id"]
    assert replay["status"] == "executing"
    assert replay["summary"]["phase"] == "draft_saved"
    assert replay["summary"]["active_target_deduplicated"] is True
    assert store.get_manager_run(current["run_id"]) == before
    assert [name for name, _ in gateway.calls] == ["get"]


@pytest.mark.parametrize("changed", ["target", "correlation", "revision"])
def test_conductor_replayed_start_rejects_changed_scope(tmp_path, monkeypatch, changed):
    conductor, gateway, store = _conductor(tmp_path)
    current = _evidence_ready(conductor)
    before = store.get_manager_run(current["run_id"])
    quote_request_id = "quote-2" if changed == "target" else "quote-1"
    if changed == "target":
        snapshot = gateway._result()
        snapshot["data"]["quoteRequestId"] = quote_request_id
        monkeypatch.setattr(gateway, "get_estimate_draft", lambda **_: snapshot)
    if changed == "revision":
        gateway.revision = "revision-2"

    replay = conductor.execute(
        operation="start",
        quote_request_id=quote_request_id,
        idempotency_key="quote-start-001",
        correlation_id="quote-correlation-002" if changed == "correlation" else "quote-correlation-001",
    )

    assert replay["ok"] is False
    assert replay["warnings"] == ["idempotency_key_conflict"]
    assert store.get_manager_run(current["run_id"]) == before
    assert all(name == "get" for name, _ in gateway.calls)


@pytest.mark.parametrize("operation", ["draft", "evidence", "decline"])
def test_resuming_planned_run_does_not_adopt_concurrent_evidence(tmp_path, monkeypatch, operation):
    conductor, gateway, store = _conductor(tmp_path)
    second, _, _ = _conductor(tmp_path, gateway)
    started = _start(conductor)
    scope = {"run_id": started["run_id"], "quote_request_id": "quote-1"}
    transition = StoreState.transition_store_quote_conductor_run
    updated = None

    def resume(self, run_id, **kwargs):
        nonlocal updated
        result = transition(self, run_id, **kwargs)
        if kwargs["status"] == "executing":
            assert second.execute(
                operation="evidence",
                **scope,
                expected_state_version=result["state_version"],
                evidence={**_EVIDENCE, "offer_count": 7},
            )["ok"]
            updated = store.get_manager_run(run_id)
        return result

    monkeypatch.setattr(StoreState, "transition_store_quote_conductor_run", resume)
    result = conductor.execute(
        operation=operation,
        **scope,
        expected_state_version=started["summary"]["state_version"],
        expected_revision=gateway.revision,
        idempotency_key="quote-resume-001",
        correlation_id="quote-correlation-001",
        evidence=deepcopy(_EVIDENCE),
        entries=deepcopy(_ENTRIES),
        coverage=deepcopy(_COVERAGE),
    )
    assert result["ok"] is False
    assert store.get_manager_run(started["run_id"]) == updated
    assert all(name == "get" for name, _ in gateway.calls)


@pytest.mark.parametrize("concurrent_progress", [False, True])
def test_conductor_replayed_start_recovers_only_empty_planned_checkpoint(tmp_path, monkeypatch, concurrent_progress):
    conductor, gateway, store = _conductor(tmp_path)
    checkpoint = StoreState.checkpoint_store_quote_conductor_run
    monkeypatch.setattr(
        StoreState,
        "checkpoint_store_quote_conductor_run",
        lambda *_, **__: {"ok": False, "error": "synthetic_interruption"},
    )
    interrupted = conductor.execute(
        operation="start",
        quote_request_id="quote-1",
        idempotency_key="quote-start-001",
        correlation_id="quote-correlation-001",
    )
    assert interrupted["ok"] is False
    before = store.get_manager_run(interrupted["run_id"])["item"]
    assert before["status"] == "planned"
    assert before["checkpoint"] == {}
    assert before["state_version"] == 1
    monkeypatch.setattr(StoreState, "checkpoint_store_quote_conductor_run", checkpoint)
    if concurrent_progress:

        def progress_before_checkpoint(*args, **kwargs):
            monkeypatch.setattr(StoreState, "checkpoint_store_quote_conductor_run", checkpoint)
            assert checkpoint(*args, **kwargs)["ok"] is True
            progressed = conductor.execute(
                operation="evidence",
                quote_request_id="quote-1",
                run_id=interrupted["run_id"],
                expected_state_version=2,
                evidence=deepcopy(_EVIDENCE),
            )
            assert progressed["ok"] is True
            return checkpoint(*args, **kwargs)

        monkeypatch.setattr(StoreState, "checkpoint_store_quote_conductor_run", progress_before_checkpoint)

    replay = conductor.execute(
        operation="start",
        quote_request_id="quote-1",
        idempotency_key="quote-start-001",
        correlation_id="quote-correlation-001",
    )

    after = store.get_manager_run(interrupted["run_id"])["item"]
    assert replay["ok"] is (not concurrent_progress)
    if concurrent_progress:
        assert replay["warnings"] == ["workflow_state_conflict"]
    assert after["checkpoint"]["phase"] == ("evidence_ready" if concurrent_progress else "new")
    assert after["state_version"] == (4 if concurrent_progress else 2)
    assert all(name == "get" for name, _ in gateway.calls)


def test_conductor_handoffs_manual_or_unsafe_evidence_without_store_write(tmp_path):
    conductor, gateway, _ = _conductor(tmp_path, _QuoteGateway(manual=True))
    manual = _start(conductor)
    assert manual["status"] == "handoff"
    assert manual["summary"]["technical_review"]["outcome"] == "handoff"
    assert manual["summary"]["technical_review"]["failure_class"] == "manual_estimate"
    assert [name for name, _ in gateway.calls] == ["get"]

    conductor, gateway, _ = _conductor(tmp_path / "unsafe")
    started = _start(conductor)
    unsafe = conductor.execute(
        operation="evidence",
        quote_request_id="quote-1",
        run_id=started["run_id"],
        expected_state_version=started["summary"]["state_version"],
        evidence={**_EVIDENCE, "offer_count": 4, "handoff_reasons": ["fitment_unverified"]},
    )
    assert unsafe["ok"] is True
    assert unsafe["status"] == "handoff"
    assert [name for name, _ in gateway.calls] == ["get"]


def test_assess_quote_evidence_allows_useful_option_count_and_handoffs_on_risk():
    assert assess_quote_evidence(_EVIDENCE)["ok"] is True
    assert assess_quote_evidence({**_EVIDENCE, "offer_count": 4})["ok"] is True
    assert assess_quote_evidence({**_EVIDENCE, "recommendation_basis": "quality"})["ok"] is True
    assert assess_quote_evidence({**_EVIDENCE, "handoff_reasons": ["discount_requested"]})["ok"] is False


def test_conductor_rejects_unknown_and_non_apply_ledger_operations(tmp_path):
    conductor, _, _ = _conductor(tmp_path)

    unknown = conductor.execute(operation="archive", quote_request_id="quote-1")
    assert unknown["ok"] is False
    assert "store_quote_conductor_operation_invalid" in unknown["warnings"]

    dry_ledger_operation = conductor.execute(operation="evidence", mode="dry_run")
    assert dry_ledger_operation["ok"] is False
    assert "store_quote_conductor_ledger_operations_require_apply" in dry_ledger_operation["warnings"]


def test_assess_quote_evidence_rejects_unknown_or_malformed_review_claims():
    unexpected = assess_quote_evidence({**_EVIDENCE, "unexpected_field": True})
    assert unexpected == {"ok": False, "error_code": "store_quote_conductor_evidence_fields_invalid"}

    malformed = assess_quote_evidence(
        {
            **_EVIDENCE,
            "handoff_reasons": "discount_requested",
        }
    )
    assert malformed["ok"] is False
    assert malformed["error_code"] == "store_quote_conductor_evidence_incomplete"
    assert malformed["blockers"] == ["handoff_reasons"]


class _OwnerApiClient:
    def __init__(self, *, prepared: dict) -> None:
        self.prepared = prepared
        self.prepare_calls: list[dict] = []
        self.invoke_calls: list[dict] = []

    def prepare_invocation(self, **kwargs) -> dict:
        self.prepare_calls.append(kwargs)
        return self.prepared

    def invoke(self, **kwargs) -> dict:
        self.invoke_calls.append(kwargs)
        return {"ok": True, "summary": {"operation": kwargs["operation_id"]}}


def test_store_quote_owner_api_uses_only_approved_operations_and_a_prepared_plan():
    client = _OwnerApiClient(
        prepared={
            "ok": True,
            "summary": {
                "operation_id": "get_estimate_draft",
                "method": "GET",
                "schema_hash": "a" * 64,
                "plan_hash": "b" * 64,
            },
        }
    )
    owner_api = StoreQuoteOwnerApi(client)

    assert owner_api.get_estimate_draft(quote_request_id="quote-1")["ok"] is True

    for operation_id, method, call in (
        (
            "replace_estimate_draft",
            "POST",
            lambda: owner_api.replace_estimate_draft(
                quote_request_id="quote-1",
                entries=_ENTRIES,
                coverage=_COVERAGE,
                expected_revision="revision-1",
                idempotency_key="owner-draft-0001",
                correlation_id="owner-correlation-0001",
                mode="dry_run",
            ),
        ),
        (
            "submit_estimate",
            "POST",
            lambda: owner_api.submit_estimate(
                quote_request_id="quote-1",
                customer_response="Проверьте опубликованную смету.",
                expected_revision="revision-1",
                idempotency_key="owner-publish-0001",
                correlation_id="owner-correlation-0001",
                mode="apply",
                dry_run_proof="c" * 64,
            ),
        ),
        (
            "reopen_estimate",
            "POST",
            lambda: owner_api.reopen_estimate(
                quote_request_id="quote-1",
                expected_revision="revision-1",
                idempotency_key="owner-reopen-0001",
                correlation_id="owner-correlation-0001",
                mode="apply",
                dry_run_proof="d" * 64,
            ),
        ),
        (
            "confirm_estimate_order_from_telegram",
            "POST",
            lambda: owner_api.confirm_estimate_order_from_telegram(
                quote_request_id="quote-1",
                published_snapshot_hash=_SNAPSHOT_HASH,
                consent_context_hash=_CONSENT_HASH,
                expected_revision="revision-1",
                idempotency_key="owner-order-0001",
                correlation_id="owner-correlation-0001",
                mode="apply",
                dry_run_proof="e" * 64,
            ),
        ),
    ):
        client.prepared["summary"] = {
            "operation_id": operation_id,
            "method": method,
            "schema_hash": "a" * 64,
            "plan_hash": "b" * 64,
        }
        assert call()["ok"] is True

    assert [call["operation_id"] for call in client.prepare_calls] == [
        "get_estimate_draft",
        "replace_estimate_draft",
        "submit_estimate",
        "reopen_estimate",
        "confirm_estimate_order_from_telegram",
    ]
    assert all(call["path_parameters"] == {"quote_request_id": "quote-1"} for call in client.prepare_calls)
    assert client.invoke_calls[0]["mode"] == "read"
    assert client.invoke_calls[3]["owner_intent"] == "store_quote_conductor_reopen_estimate"
    assert all(call["expected_plan_hash"] == "b" * 64 for call in client.invoke_calls)
    assert [call["_use_server_dry_run_revision"] for call in client.invoke_calls] == [False, True, False, False, False]


def test_store_quote_owner_api_reopen_uses_no_request_body():
    client = _OwnerApiClient(
        prepared={
            "ok": True,
            "summary": {
                "operation_id": "reopen_estimate",
                "method": "POST",
                "schema_hash": "a" * 64,
                "plan_hash": "b" * 64,
            },
        }
    )

    result = StoreQuoteOwnerApi(client).reopen_estimate(
        quote_request_id="quote-1",
        expected_revision="revision-1",
        idempotency_key="owner-reopen-body-0001",
        correlation_id="owner-correlation-body-0001",
        mode="dry_run",
    )

    assert result["ok"] is True
    assert client.prepare_calls == [
        {
            "operation_id": "reopen_estimate",
            "path_parameters": {"quote_request_id": "quote-1"},
            "body": None,
            "expected_revision": "revision-1",
        }
    ]
    assert client.invoke_calls[0]["body"] is None


def test_store_quote_owner_api_fails_closed_before_invoke_when_the_operation_contract_changes():
    unprepared_client = _OwnerApiClient(prepared={"ok": False, "summary": {"error_code": "owner_unavailable"}})
    assert StoreQuoteOwnerApi(unprepared_client).get_estimate_draft(quote_request_id="quote-1")["ok"] is False
    assert unprepared_client.invoke_calls == []

    changed_client = _OwnerApiClient(
        prepared={
            "ok": True,
            "summary": {
                "operation_id": "submit_estimate",
                "method": "DELETE",
                "schema_hash": "a" * 64,
                "plan_hash": "b" * 64,
            },
        }
    )
    blocked = StoreQuoteOwnerApi(changed_client).submit_estimate(
        quote_request_id="quote-1",
        customer_response="Проверьте опубликованную смету.",
        expected_revision="revision-1",
        idempotency_key="owner-publish-contract-0001",
        correlation_id="owner-correlation-contract-0001",
        mode="apply",
    )

    assert blocked["ok"] is False
    assert blocked["summary"]["error_code"] == "store_quote_owner_operation_contract_changed"
    assert changed_client.invoke_calls == []


def test_verified_refusal_does_not_claim_fictitious_offers_or_permit_order(tmp_path):
    conductor, gateway, store = _conductor(tmp_path)
    run = _start(conductor)

    def invoke(operation, revision="", **kwargs):
        return conductor.execute(
            operation=operation,
            run_id=run["run_id"],
            expected_state_version=run["summary"]["state_version"],
            expected_revision=revision,
            quote_request_id="quote-1",
            idempotency_key=f"quote-{operation}-001",
            correlation_id="quote-correlation-001",
            **kwargs,
        )

    run = invoke("evidence", evidence={"offer_count": 0, "recommendation_basis": "no_offer"})
    assert run["ok"], run
    assert not invoke("draft", "revision-1", entries=deepcopy(_ENTRIES), coverage=deepcopy(_COVERAGE))["ok"]
    assert not invoke("draft", "revision-1", entries=[], coverage=deepcopy(_COVERAGE))["ok"]
    run = invoke(
        "draft",
        "revision-1",
        entries=[],
        coverage=[{"requestItemId": "item-1", "state": "DECLINED", "clientReason": "Synthetic unavailable"}],
    )
    assert run["ok"], run
    run = invoke("publish", "revision-2", customer_response="No suitable part found")
    assert run["ok"] and run["summary"]["phase"] == "decline_published", run
    assert run["summary"]["technical_review"]["offers"] == 0
    assert run["verification"]["readback_verified"] is True
    assert run["summary"]["revision_sha256"] == sha256(b"revision-3").hexdigest()
    assert gateway.status == "DECLINED"
    assert not invoke(
        "order", "revision-3", consent_context_hash=_CONSENT_HASH, published_snapshot_hash=_SNAPSHOT_HASH
    )["ok"]
    assert not any(name == "confirm" for name, _ in gateway.calls)
    assert "Synthetic unavailable" not in json.dumps(store.get_manager_run(run["run_id"], include_events=True))


@pytest.mark.parametrize(
    "purchase,delivery,expenses,lower,upper",
    [
        (700, 0, 0, 100000, 100000),
        ("690.05", "9.90", "0.05", 100000, 100000),
        ("0.01", 0, 0, 1, 2),
    ],
)
def test_price_preview_is_offline_and_does_not_pick_rounding(purchase, delivery, expenses, lower, upper):
    conductor = StoreQuoteConductor(store=None, gateway=None)
    amounts = {"purchase": purchase, "delivery": delivery, "expenses": expenses}
    assert not conductor.execute(operation="price_preview", evidence=amounts)["ok"]
    result = conductor.execute(operation="price_preview", mode="dry_run", evidence=amounts)
    assert result["ok"]
    summary = result["summary"]
    assert summary["price_kopecks"] == (lower if lower == upper else None)
    assert (summary["lower_kopecks"], summary["upper_kopecks"]) == (lower, upper)
    assert summary["rounding_required"] == (lower != upper)


@pytest.mark.parametrize("amount", [None, True, -1, "1.001", "NaN", 0, "1e2", "", 10**10, 1.1])
def test_price_preview_rejects_invalid_cost_or_missing_terms(amount):
    conductor = StoreQuoteConductor(store=None, gateway=None)
    for terms in ({"purchase": amount, "delivery": 0, "expenses": 0}, {"purchase": 700, "expenses": 0}):
        assert not conductor.execute(operation="price_preview", mode="dry_run", evidence=terms)["ok"]


def test_explicit_preview_cannot_create_or_transition_quote_run(tmp_path, monkeypatch):
    conductor, gateway, store = _conductor(tmp_path)
    blocked = conductor.execute(
        operation="start",
        mode="dry_run",
        quote_request_id="quote-1",
        idempotency_key="quote-start-001",
        correlation_id="quote-correlation-001",
    )
    assert not blocked["ok"] and not gateway.calls and not blocked["run_id"]
    ready = _evidence_ready(conductor)
    run_id = ready["run_id"]
    before = store.get_manager_run(run_id, include_events=True)
    args = {
        "operation": "draft",
        "mode": "dry_run",
        "run_id": run_id,
        "expected_state_version": ready["summary"]["state_version"],
        "quote_request_id": "quote-1",
        "expected_revision": gateway.revision,
        "idempotency_key": "quote-draft-001",
        "correlation_id": "quote-correlation-001",
        "entries": deepcopy(_ENTRIES),
        "coverage": deepcopy(_COVERAGE),
    }
    gateway.has_offers = True
    assert conductor.execute(**args)["status"] == "conflict"
    assert store.get_manager_run(run_id, include_events=True) == before
    gateway.has_offers = False
    monkeypatch.setattr(
        gateway,
        "replace_estimate_draft",
        lambda **kw: {"ok": False, "error": {"code": "QUOTE_ESTIMATE_DELIVERY_EXPIRED"}},
    )
    assert not conductor.execute(**args)["ok"]
    assert store.get_manager_run(run_id, include_events=True) == before


def test_comment_only_draft_cannot_turn_positive_evidence_into_a_refusal(tmp_path):
    conductor, gateway, _ = _conductor(tmp_path)
    ready = _evidence_ready(conductor)
    comment = {"type": "comment", "html": "<p>Note</p>"}
    result = conductor.execute(
        operation="draft",
        run_id=ready["run_id"],
        expected_state_version=ready["summary"]["state_version"],
        quote_request_id="quote-1",
        expected_revision=gateway.revision,
        idempotency_key="quote-draft-001",
        correlation_id="quote-correlation-001",
        entries=[comment],
        coverage=[{"requestItemId": "item-1", "state": "DECLINED", "clientReason": "No stock"}],
    )
    assert not result["ok"]
    assert not any(name == "replace" for name, _ in gateway.calls)


def test_publish_blocks_changed_draft_even_with_same_revision(tmp_path):
    conductor, gateway, _ = _conductor(tmp_path)
    drafted = _draft_saved(conductor)
    gateway.estimate["entries"] = [{"type": "comment", "html": "<p>Note</p>"}]
    result = conductor.execute(
        operation="publish",
        run_id=drafted["run_id"],
        expected_state_version=drafted["summary"]["state_version"],
        quote_request_id="quote-1",
        expected_revision=gateway.revision,
        idempotency_key="quote-publish-001",
        correlation_id="quote-correlation-001",
        customer_response="Synthetic response",
    )
    assert result["status"] == "conflict"
    assert not any(name == "submit" for name, _ in gateway.calls)
