"""Preserve partial supplier-read evidence while accepting the prior producer."""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

import autostop_manager.store_api as store_api_module

from test_store_api import _Response, _client, _envelope


def test_store_reference_action_list_matches_manager_consumer():
    reference = Path(__file__).resolve().parents[1] / "docs/agent/references/store-api.md"
    line = next(
        line for line in reference.read_text().splitlines() if line.startswith("Allowlisted management actions:")
    )
    names = set(re.findall(r"`([a-z_]+)`", line.split(".", 1)[0]))
    assert names == store_api_module.STORE_MANAGEMENT_OPERATIONS


@pytest.mark.parametrize(
    "warnings",
    [
        [],
        ["sourcing_provider_deadline_exceeded"],
        ["sourcing_provider_capacity_exhausted"],
        ["sourcing_provider_unavailable"],
        ["armtek_stock_quantity_unverified", "armtek_provider_warning"],
        ["armtek_rate_limited"],
    ],
)
def test_sourcing_search_preserves_partial_warnings_and_old_producer(monkeypatch, warnings):
    payload = _envelope(
        summary={"entity": "store_sourcing_offer", "matches": 1},
        items=[
            {
                "entity": "store_sourcing_offer",
                "id": "synthetic-offer",
                "provider": "synthetic",
                "article": "TEST-PART",
                "fitment_confidence": "UNVERIFIED",
            }
        ],
        next_cursor=None,
    )
    payload["warnings"] = warnings
    monkeypatch.setattr(store_api_module, "urlopen", lambda *a, **kw: _Response(payload))
    result = _client(quote_token="synthetic-quote-secret").search(entity="store_sourcing_offer", query_text="TEST-PART")
    assert result["ok"] is True
    assert result["warnings"] == warnings
    assert result["items"][0]["fitment_confidence"] == "UNVERIFIED"
    assert "synthetic-quote-secret" not in str(result)


@pytest.mark.parametrize(
    ("provider", "pickup_date", "deadline", "valid"),
    [
        ("berg", "2026-12-05", "2026-12-05T00:45:00+07:00", True),
        ("rossko", "2026-12-04", "2026-12-04T10:00:00Z", True),
        ("rossko", "2026-02-30", None, False),
        ("berg", "2026-12-05", "2026-12-05T00:45:00", False),
        ("berg", "2026-12-05", "2026-12-05T00:45+07:00", False),
        ("armtek", "2026-12-05", "2026-12-05T00:45:00+07:00", False),
    ],
)
def test_sourcing_search_accepts_only_valid_receiving_terms(monkeypatch, provider, pickup_date, deadline, valid):
    offer = {
        "entity": "store_sourcing_offer",
        "id": "synthetic-offer",
        "provider": provider,
        "pickup_date": pickup_date,
        "supplier_valid_until": deadline,
    }
    payload = _envelope(summary={"entity": "store_sourcing_offer", "matches": 1}, items=[offer])
    monkeypatch.setattr(store_api_module, "urlopen", lambda *args, **kwargs: _Response(payload))

    result = _client(quote_token="synthetic-quote-secret").search(entity="store_sourcing_offer", query_text="TEST-PART")

    assert result["ok"] is valid
    if valid:
        assert result["items"] == [offer]
    else:
        assert result["summary"]["error_code"] == "store_response_schema_invalid"


@pytest.mark.parametrize(
    ("proof_provider", "delivery", "price_basis", "valid"),
    [
        ("berg", "Самовывоз 04.12.2026 с 11:00 до 13:00", "CONFIRMED_PURCHASE", True),
        ("rossko", "Самовывоз 04.12.2026 с 11:00 до 13:00", "CONFIRMED_PURCHASE", False),
        ("berg", None, "CONFIRMED_PURCHASE", False),
        ("berg", "Самовывоз 04.12.2026 с 11:00 до 13:00", "PUBLIC_RETAIL", False),
    ],
)
def test_sourcing_search_validates_the_quote_proof_and_terms_together(
    monkeypatch, proof_provider, delivery, price_basis, valid
):
    offer = {
        "entity": "store_sourcing_offer",
        "id": "synthetic-berg-offer",
        "provider": "berg",
        "pickup_date": "2026-12-04",
        "supplier_valid_until": "2026-12-04T12:00:00+07:00",
        "price_basis": price_basis,
        "sourcing_proof": f"{proof_provider}.c3ludGhldGlj.{'a' * 64}",
    }
    if delivery is not None:
        offer["quote_delivery"] = delivery
    payload = _envelope(summary={"entity": "store_sourcing_offer", "matches": 1}, items=[offer])
    monkeypatch.setattr(store_api_module, "urlopen", lambda *args, **kwargs: _Response(payload))

    result = _client(quote_token="synthetic-quote-secret").search(entity="store_sourcing_offer", query_text="TEST-PART")

    assert result["ok"] is valid
    if valid:
        assert result["items"] == [offer]
    else:
        assert result["summary"]["error_code"] == "store_response_schema_invalid"


def test_armtek_offer_uses_existing_sourcing_contract(monkeypatch):
    filters = {"armtek_brand": "DEMO", "required_qty": 2}
    offer = {
        "entity": "store_sourcing_offer",
        "id": "armtek-demo",
        "provider": "armtek",
        "source_ref": "opaque-armtek-reference",
        "article": "DEMO-123",
        "brand": "DEMO",
        "purchase_price": 123.45,
        "available_qty": 4,
        "lead_time_days": 2,
        "estimated_delivery_at": "2026-12-05T12:00:00+07:00",
        "guaranteed_delivery_at": "2026-12-06T16:00:00+07:00",
        "delivery_probability_percent": "96.50",
        "price_basis": "CONFIRMED_PURCHASE",
        "fitment_confidence": "UNVERIFIED",
    }
    payload = _envelope(
        summary={"entity": "store_sourcing_offer", "matches": 1, "armtek_status": "returned"},
        items=[offer],
        next_cursor=None,
    )

    def fake_open(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)
        assert query["entity"] == ["store_sourcing_offer"]
        assert query["query"] == ["DEMO-123"]
        assert json.loads(query["filters"][0]) == filters
        assert request.get_header("Authorization") == "Bearer synthetic-quote-secret"
        return _Response(payload)

    monkeypatch.setattr(store_api_module, "urlopen", fake_open)
    result = _client(quote_token="synthetic-quote-secret").search(
        entity="store_sourcing_offer", query_text="DEMO-123", filters=filters, limit=8
    )
    assert result["ok"] is True
    assert result["items"] == [offer]
    assert result["summary"]["armtek_status"] == "returned"


@pytest.mark.parametrize(
    "status",
    ["no_offers", "partial", "disabled", "invalid_query", "skipped_by_limit", "truncated", "unavailable"],
)
def test_sourcing_exposes_the_reason_an_armtek_offer_is_missing(monkeypatch, status):
    payload = _envelope(summary={"entity": "store_sourcing_offer", "matches": 0, "armtek_status": status})
    monkeypatch.setattr(store_api_module, "urlopen", lambda *a, **kw: _Response(payload))
    result = _client(quote_token="synthetic-quote-secret").search(
        entity="store_sourcing_offer", query_text="TEST-PART", filters={"armtek_brand": "DEMO"}
    )
    assert result["ok"] is True
    assert result["summary"]["armtek_status"] == status


@pytest.mark.parametrize(
    ("provider", "terms", "valid"),
    [
        ("armtek", {}, True),
        ("armtek", {"estimated_delivery_at": None, "guaranteed_delivery_at": "2026-12-05T12:00:00+07:00"}, True),
        ("armtek", {"guaranteed_delivery_at": "2026-12-05T12:00:00"}, False),
        ("armtek", {"estimated_delivery_at": "2026-02-30T12:00:00+07:00"}, False),
        ("armtek", {"delivery_probability_percent": "100.001"}, False),
        ("armtek", {"delivery_probability_percent": 99}, False),
        ("armtek", {"delivery_probability_percent": None}, True),
        ("berg", {"estimated_delivery_at": "2026-12-05T12:00:00+07:00"}, False),
    ],
)
def test_armtek_terms_remain_private_to_the_provider_projection(monkeypatch, provider, terms, valid):
    payload = _envelope(
        summary={"entity": "store_sourcing_offer", "matches": 1},
        items=[{"entity": "store_sourcing_offer", "id": "synthetic", "provider": provider, **terms}],
    )
    monkeypatch.setattr(store_api_module, "urlopen", lambda *a, **kw: _Response(payload))
    result = _client(quote_token="synthetic-quote-secret").search(entity="store_sourcing_offer", query_text="TEST-PART")
    assert result["ok"] is valid
    if valid:
        assert result["items"] == payload["items"]
    else:
        assert result["summary"]["error_code"] == "store_response_schema_invalid"


@pytest.mark.parametrize(
    ("entity", "status"),
    [("store_sourcing_offer", "returned"), ("store_sourcing_offer", []), ("store_order", "disabled")],
)
def test_sourcing_rejects_inconsistent_or_misplaced_armtek_status(monkeypatch, entity, status):
    payload = _envelope(summary={"entity": entity, "matches": 0, "armtek_status": status})
    monkeypatch.setattr(store_api_module, "urlopen", lambda *a, **kw: _Response(payload))
    result = _client(quote_token="synthetic-quote-secret").search(entity=entity, query_text="TEST-PART")
    assert result["ok"] is False
    assert result["summary"]["error_code"] == "store_response_schema_invalid"


@pytest.mark.parametrize("warning", sorted(store_api_module._SOURCING_WARNING_VALUES))
def test_empty_sourcing_partial_warning_is_not_dropped(monkeypatch, warning):
    payload = _envelope(summary={"entity": "store_sourcing_offer", "matches": 0}, next_cursor=None)
    payload["warnings"] = [warning]
    monkeypatch.setattr(store_api_module, "urlopen", lambda *a, **kw: _Response(payload))
    result = _client(quote_token="synthetic-quote-secret").search(entity="store_sourcing_offer", query_text="TEST-PART")
    assert result["ok"] is True
    assert result["items"] == []
    assert result["warnings"] == [warning]


@pytest.mark.parametrize("warning", sorted(store_api_module._SOURCING_WARNING_VALUES))
@pytest.mark.parametrize("contract", ["runtime", "digest", "entity", "action", "order_search"])
def test_sourcing_warning_rejected_on_other_contracts(warning, contract):
    payload = _envelope()
    payload["warnings"] = [warning]
    with pytest.raises(ValueError, match="only for sourcing searches"):
        store_api_module._validate_contract_payload(
            payload,
            response_contract="search" if contract == "order_search" else contract,
            expected_entity="store_order",
            expected_detail=None,
            expected_operation="set_order_payment_status" if contract == "action" else None,
        )


def test_sourcing_unknown_warning_remains_fail_closed(monkeypatch):
    payload = _envelope(summary={"entity": "store_sourcing_offer", "matches": 0})
    payload["warnings"] = ["arbitrary_provider_message"]
    monkeypatch.setattr(store_api_module, "urlopen", lambda *a, **kw: _Response(payload))
    result = _client(quote_token="synthetic-quote-secret").search(entity="store_sourcing_offer", query_text="TEST-PART")
    assert result["ok"] is False
    assert result["summary"]["error_code"] == "store_response_schema_invalid"
