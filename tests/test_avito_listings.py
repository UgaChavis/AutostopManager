from __future__ import annotations

import io
import json
from urllib.error import HTTPError, URLError

import pytest

from autostop_manager import avito_listings


class _Response:
    def __init__(self, payload: object):
        if isinstance(payload, bytes):
            self.body = payload
        else:
            self.body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        return False

    def read(self, limit: int = -1):
        return self.body if limit < 0 else self.body[:limit]


def _listing(**overrides):
    listing = {
        "ad_id": "8386499447",
        "url": "https://www.avito.ru/krasnoyarsk/zapchasti_i_aksessuary/bamper_8386499447",
        "title": "Бампер Toyota Camry",
        "description": "Б/у, хорошее состояние. Телефон +7 999 123-45-67; email parts@example.org",
        "price": 35_900,
        "price_text": "35 900 ₽",
        "price_is_from": False,
        "price_not_published": False,
        "is_free": False,
        "location": {"name": "Красноярск", "address": "улица Ленина, 1"},
        "parameters": [{"name": "Состояние", "value": "Б/у"}],
        "seller": {
            "id": "seller-private-id",
            "name": "Иван Иванов",
            "type": "Частное лицо",
            "rating": 4.9,
            "reviews_count": 13,
            "reviews": "13 отзывов",
            "phone": "+7 999 123-45-67",
            "summary": "Иван, звоните по телефону +7 999 123-45-67",
        },
        "delivery": {"available": True, "label": "Авито Доставка", "phone": "+7 999 123-45-67"},
        "published_at": "2026-09-16T19:51:58Z",
        "coordinates": {"lat": 56.0106, "lng": 92.8526},
    }
    listing.update(overrides)
    return listing


def _install_response(monkeypatch, payload, *, base_url="http://127.0.0.1:8765"):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    monkeypatch.setattr(avito_listings, "_API_BASE_URL", base_url)
    calls = []

    def fake_open_request(request, timeout):
        calls.append((request, timeout))
        return _Response(payload)

    monkeypatch.setattr(avito_listings, "_open_request", fake_open_request)
    return calls


def test_search_sends_bounded_request_and_returns_normalized_non_pii_listing(monkeypatch):
    calls = _install_response(monkeypatch, {"ok": True, "data": {"listings": [_listing()]}})

    result = avito_listings.avito_search_listings(
        "Toyota 52159-0E901",
        location="krasnoyarsk",
        category="zapchasti_i_aksessuary",
        price_min=100,
        price_max=50_000,
        delivery_only=True,
    )

    assert result["ok"] is True
    assert result["verification"] == "provider_response_received"
    assert result["count"] == 1
    assert result["listings"][0] == {
        "source": "avito",
        "listing_id": "8386499447",
        "url": "https://www.avito.ru/krasnoyarsk/zapchasti_i_aksessuary/bamper_8386499447",
        "title": "Бампер Toyota Camry",
        "description": "Б/у, хорошее состояние. Телефон [redacted]; email [redacted]",
        "description_source": "description",
        "price_rub": 35_900,
        "price_text": "35 900 ₽",
        "price_qualifier": "fixed",
        "city": "Красноярск",
        "condition": "Б/у",
        "seller": {
            "name": "Иван Иванов",
            "type": "Частное лицо",
            "rating": 4.9,
            "reviews_count": 13,
            "reviews": "13 отзывов",
        },
        "delivery": {"available": True, "label": "Авито Доставка"},
        "availability": None,
        "published_at": "2026-09-16T19:51:58Z",
        "published_or_raised_text": None,
        "observed_at": result["listings"][0]["observed_at"],
        "status": "lead",
        "fitment_confirmed": False,
        "availability_confirmed": False,
    }
    assert result["listings"][0]["seller"]["name"] == "Иван Иванов"
    assert "seller-private-id" not in repr(result)
    assert "+7 999 123-45-67" not in repr(result)
    assert "reef-secret-test-key" not in repr(result)

    request, timeout = calls[0]
    assert request.full_url == "http://127.0.0.1:8765/avito/v1/search"
    assert request.get_method() == "POST"
    assert request.get_header("X-api-key") == "reef-secret-test-key"
    assert timeout == 30.0
    payload = json.loads(request.data)
    assert payload == {
        "query": "Toyota 52159-0E901",
        "location": "krasnoyarsk",
        "category": "zapchasti_i_aksessuary",
        "page": 1,
        "delivery_only": True,
        "price_min": 100,
        "price_max": 50_000,
    }
    assert "limit" not in payload


def test_search_limits_normalized_rows_without_hidden_page_loop(monkeypatch):
    calls = _install_response(
        monkeypatch,
        {"ok": True, "data": {"listings": [_listing(), _listing(ad_id="8386499450")]}},
    )

    result = avito_listings.avito_search_listings("brake pad", limit=1)

    assert result["ok"] is True
    assert result["count"] == 1
    assert len(result["listings"]) == 1
    assert len(calls) == 1


def test_search_ignores_overflowing_seller_rating_without_internal_error(monkeypatch):
    listing = _listing()
    listing["seller"]["rating"] = 10**400
    calls = _install_response(monkeypatch, {"ok": True, "data": {"listings": [listing]}})

    result = avito_listings.avito_search_listings("synthetic part")

    assert result["ok"] is True
    assert result["count"] == 1
    assert result["listings"][0]["seller"]["rating"] is None
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [b'{"ok":true,"data":{"price":' + b"9" * 5_000 + b"}}", b"[" * 20_000 + b"0" + b"]" * 20_000],
    ids=["integer-limit", "nesting-limit"],
)
def test_search_returns_malformed_response_for_excessive_json_numbers_or_nesting(monkeypatch, body):
    calls = _install_response(monkeypatch, body)

    result = avito_listings.avito_search_listings("synthetic part")

    assert result == {
        "ok": False,
        "source": "avito",
        "error": "malformed_response",
        "provider_code": None,
        "http_status": 200,
        "retryable": False,
    }
    assert len(calls) == 1


def test_search_deduplicates_by_listing_id_or_source_url(monkeypatch):
    first = _listing()
    duplicate_id = _listing(
        url="https://www.avito.ru/krasnoyarsk/other/bamper_8386499447",
        title="Duplicate ID",
    )
    duplicate_url = _listing(ad_id="8386499450", title="Duplicate URL")
    _install_response(
        monkeypatch,
        {"ok": True, "data": {"listings": [first, duplicate_id, duplicate_url]}},
    )

    result = avito_listings.avito_search_listings("bumper")

    assert result["ok"] is True
    assert result["count"] == 1
    assert result["listings"][0]["listing_id"] == "8386499447"


@pytest.mark.parametrize(
    "override",
    [
        {"url": None},
        {"url": "https://example.com/krasnoyarsk/part_8386499447"},
    ],
)
def test_search_skips_rows_without_original_avito_source_url(monkeypatch, override):
    _install_response(monkeypatch, {"ok": True, "data": {"listings": [_listing(**override)]}})

    result = avito_listings.avito_search_listings("part")

    assert result == {
        "ok": False,
        "source": "avito",
        "error": "malformed_response",
        "provider_count": 1,
        "scanned_count": 1,
        "rejected_count": 1,
        "duplicate_count": 0,
        "unscanned_count": 0,
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": "1HGCM82633A004352"},
        {"query": "engine part person@example.org"},
        {"query": "+7 999 123-45-67"},
        {"query": "Toyota alternator", "location": "password=secret-value"},
    ],
)
def test_search_rejects_sensitive_input_before_network(monkeypatch, kwargs):
    monkeypatch.delenv("REEFAPI_API_KEY", raising=False)
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_search_listings(**kwargs)

    assert result["ok"] is False
    assert "sensitive" in result["error"] or result["error"] == "invalid_location"


@pytest.mark.parametrize(
    ("field", "value", "expected_error"),
    [
        ("page", 0, "invalid_page"),
        ("page", 31, "invalid_page"),
        ("limit", 0, "invalid_limit"),
        ("limit", 51, "invalid_limit"),
        ("limit", True, "invalid_limit"),
        ("price_min", -1, "invalid_price_min"),
        ("price_max", 1.5, "invalid_price_max"),
        ("delivery_only", 1, "invalid_delivery_filter"),
    ],
)
def test_search_rejects_out_of_bounds_arguments(monkeypatch, field, value, expected_error):
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_search_listings("brake pad", **{field: value})

    assert result["ok"] is False
    assert result["error"] == expected_error


def test_search_dry_run_marks_configuration_only_and_does_not_need_key(monkeypatch):
    monkeypatch.delenv("REEFAPI_API_KEY", raising=False)
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_search_listings("mirror", dry_run=True)

    assert result == {
        "ok": True,
        "source": "avito",
        "dry_run": True,
        "verification": "configuration_only",
        "request": {
            "query": "mirror",
            "location": "krasnoyarsk",
            "category": "zapchasti_i_aksessuary",
            "page": 1,
            "delivery_only": False,
            "limit": 50,
        },
        "count": 0,
        "listings": [],
    }


@pytest.mark.parametrize(
    ("override", "expected_price", "expected_text", "expected_qualifier"),
    [
        ({"is_free": True, "price": 0, "price_text": None}, 0, "Бесплатно", "free"),
        ({"price_not_published": True, "price": 100, "price_text": None}, None, "Цена не указана", "unpublished"),
        ({"price_is_from": True, "price": 500, "price_text": None}, 500, "от 500 ₽", "from"),
        ({"price_min": 100, "price_max": 250, "price": 100, "price_text": None}, None, "100–250 ₽", "range"),
        ({"price": 500, "price_text": "от 500 ₽"}, 500, "от 500 ₽", "from"),
        ({"price": 500, "price_text": "от 5 000 ₽"}, None, "от 5 000 ₽", "from"),
        ({"price": 500, "price_text": "от 500 ₽/мес."}, None, "от 500 ₽/мес.", "from"),
        ({"price": 500, "price_text": "500 ₽ доставка бесплатно"}, None, "500 ₽ доставка бесплатно", "unknown"),
        ({"price": 500, "price_text": "не даром"}, None, "не даром", "unknown"),
        ({"price": 0, "price_text": "Отдам даром"}, 0, "Отдам даром", "free"),
        ({"price": 0, "price_text": "Бесплатно"}, 0, "Бесплатно", "free"),
        ({"price": 100, "price_text": "Цена не указана"}, None, "Цена не указана", "unpublished"),
    ],
)
def test_search_preserves_price_qualifier(monkeypatch, override, expected_price, expected_text, expected_qualifier):
    _install_response(monkeypatch, {"ok": True, "data": {"listings": [_listing(**override)]}})

    result = avito_listings.avito_search_listings("part")

    listing = result["listings"][0]
    assert listing["price_rub"] == expected_price
    assert listing["price_text"] == expected_text
    assert listing["price_qualifier"] == expected_qualifier


@pytest.mark.parametrize(
    "label",
    ["15 000 ₽", "до 1 500 ₽", "1500 ₽/мес.", "1 500,50 ₽", "Залог 1500", "1500 ₽?", "1500 ₽ вместо 5000 ₽", []],
)
def test_search_preserves_the_lead_but_not_a_conflicting_fixed_price(monkeypatch, label):
    ad = _listing(price=1_500, price_text=label)
    _install_response(monkeypatch, {"ok": True, "data": {"listings": [ad]}})

    row = avito_listings.avito_search_listings("part")["listings"][0]

    assert row["status"] == "lead"
    assert (row["price_rub"], row["price_qualifier"]) == (None, "unknown")
    assert row["price_text"] == (label or None)


@pytest.mark.parametrize(
    "label",
    [
        "1 500 ₽",
        "1\u202f500,00 руб.",
        "1500",
        "1&nbsp;500 <b>₽</b>",
        "1 500 ₽/шт.",
        "Цена: 1 500 рублей",
        None,
        "",
        "  ",
    ],
)
def test_search_retains_matching_ruble_captions_or_absent_text(monkeypatch, label):
    ad = _listing(price=1_500, price_text=label)
    _install_response(monkeypatch, {"ok": True, "data": {"listings": [ad]}})

    row = avito_listings.avito_search_listings("part")["listings"][0]

    assert (row["price_rub"], row["price_qualifier"]) == (1_500, "fixed")


def test_search_empty_results_are_a_valid_live_response(monkeypatch):
    _install_response(monkeypatch, {"ok": True, "data": {"listings": []}})

    result = avito_listings.avito_search_listings("nonexistent part")

    assert result == {
        "ok": True,
        "source": "avito",
        "verification": "provider_response_received",
        "count": 0,
        "listings": [],
        "provider_count": 0,
        "scanned_count": 0,
        "rejected_count": 0,
        "duplicate_count": 0,
        "unscanned_count": 0,
    }


def test_search_uses_avito_delivery_when_delivery_is_missing(monkeypatch):
    _install_response(
        monkeypatch,
        {
            "ok": True,
            "data": {
                "listings": [
                    _listing(
                        delivery=None,
                        avito_delivery={"available": True, "label": "Авито Доставка"},
                    )
                ]
            },
        },
    )

    result = avito_listings.avito_search_listings("part")

    assert result["listings"][0]["delivery"] == {
        "available": True,
        "label": "Авито Доставка",
    }


def test_search_prefers_explicit_false_delivery_flag(monkeypatch):
    _install_response(
        monkeypatch,
        {
            "ok": True,
            "data": {
                "listings": [
                    _listing(
                        delivery=False,
                        avito_delivery={"available": True, "label": "Авито Доставка"},
                    )
                ]
            },
        },
    )

    result = avito_listings.avito_search_listings("part")

    assert result["listings"][0]["delivery"] == {"available": False, "label": None}


def test_search_malformed_response_is_sanitized(monkeypatch):
    _install_response(monkeypatch, {"ok": True, "data": {"items": [_listing()]}})

    result = avito_listings.avito_search_listings("part")

    assert result == {"ok": False, "source": "avito", "error": "malformed_response"}


@pytest.mark.parametrize(
    ("status", "error", "retryable"),
    [
        (401, "authentication_failed", False),
        (402, "quota_exceeded", False),
        (403, "provider_forbidden", False),
        (404, "listing_not_found", False),
        (429, "rate_limited", True),
        (502, "provider_unavailable", True),
        (503, "provider_unavailable", True),
        (504, "provider_timeout", True),
    ],
)
def test_search_maps_http_errors_without_echoing_response_or_key(monkeypatch, status, error, retryable):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    monkeypatch.setattr(avito_listings, "_API_BASE_URL", "http://127.0.0.1:8765")

    def fail_request(_request, timeout):
        raise HTTPError("https://api.reefapi.com/avito/v1/search", status, "token=reef-secret-test-key", {}, None)

    monkeypatch.setattr(avito_listings, "_open_request", fail_request)
    result = avito_listings.avito_search_listings("part")

    assert result == {
        "ok": False,
        "source": "avito",
        "error": error,
        "provider_code": None,
        "http_status": status,
        "retryable": retryable,
    }
    assert "reef-secret-test-key" not in repr(result)


def test_search_timeout_is_bounded_and_does_not_retry_a_chargeable_request(monkeypatch):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    calls = []

    def time_out(_request, timeout):
        calls.append(timeout)
        raise TimeoutError("key=reef-secret-test-key")

    monkeypatch.setattr(avito_listings, "_open_request", time_out)

    result = avito_listings.avito_search_listings("part")

    assert result == {
        "ok": False,
        "source": "avito",
        "error": "provider_timeout",
        "provider_code": None,
        "http_status": None,
        "retryable": True,
    }
    assert calls == [30.0]
    assert "reef-secret-test-key" not in repr(result)


def test_search_provider_error_maps_rate_limit_and_hides_provider_message(monkeypatch):
    _install_response(
        monkeypatch,
        {
            "ok": False,
            "data": None,
            "error": {"code": "RATE_LIMITED", "message": "key=reef-secret-test-key"},
        },
    )

    result = avito_listings.avito_search_listings("part")

    assert result == {
        "ok": False,
        "source": "avito",
        "error": "rate_limited",
        "provider_code": "RATE_LIMITED",
        "http_status": 200,
        "retryable": True,
    }
    assert "reef-secret-test-key" not in repr(result)


def test_search_requires_key_for_live_request(monkeypatch):
    monkeypatch.delenv("REEFAPI_API_KEY", raising=False)
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_search_listings("part")

    assert result == {"ok": False, "source": "avito", "error": "api_key_missing"}


def test_injected_base_url_accepts_only_reefapi_or_loopback(monkeypatch):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    bad = avito_listings._request_json("search", {"query": "part"}, base_url="https://api.reefapi.com.evil.test")
    good = avito_listings._safe_base_url("http://127.0.0.1:8765")

    assert bad == {"ok": False, "error": "invalid_api_base_url"}
    assert good == "http://127.0.0.1:8765"


def test_request_uses_bounded_transport_and_opens_only_configured_origin(monkeypatch):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    monkeypatch.setattr(avito_listings, "_API_BASE_URL", "http://127.0.0.1:8765")
    opened = []

    def fake_urlopen(request, **kwargs):
        opened.append((request, kwargs))
        return _Response({"ok": True, "data": {"listings": []}})

    monkeypatch.setattr(avito_listings, "urlopen", fake_urlopen)

    result = avito_listings.avito_search_listings("part")

    assert result["ok"] is True
    assert len(opened) == 1
    request, options = opened[0]
    assert request.full_url == "http://127.0.0.1:8765/avito/v1/search"
    assert request.get_method() == "POST"
    assert options["timeout"] == 30.0
    assert options["maximum"] == 5_000_001
    assert options["error_maximum"] == 64_000
    assert options["follow_redirects"] is False
    assert options["truncate"] is True
    assert options["preserve_error_status"] is True
    assert options["wait_for_cleanup"] is True
    assert options["admission"] is avito_listings._HTTP_ADMISSION
    assert callable(options["on_response_headers"])


def test_read_listing_accepts_numeric_id_and_returns_normalized_card(monkeypatch):
    calls = _install_response(monkeypatch, {"ok": True, "data": _listing()})

    result = avito_listings.avito_read_listing("8386499447")

    assert result["ok"] is True
    assert result["verification"] == "provider_response_received"
    assert result["listing"]["listing_id"] == "8386499447"
    assert result["listing"]["availability_confirmed"] is False
    request, _timeout = calls[0]
    assert request.full_url.endswith("/avito/v1/listing")
    assert json.loads(request.data) == {"ad_id": "8386499447"}
    assert result["listing"]["seller"]["name"] == "Иван Иванов"


def test_read_listing_rejects_a_different_returned_listing(monkeypatch):
    _install_response(
        monkeypatch,
        {
            "ok": True,
            "data": _listing(
                ad_id="8386499450",
                url="https://www.avito.ru/krasnoyarsk/part_8386499450",
            ),
        },
    )

    result = avito_listings.avito_read_listing("8386499447")

    assert result == {"ok": False, "source": "avito", "error": "malformed_response"}


@pytest.mark.parametrize("operation", ["read", "search"])
def test_listing_url_must_reference_the_same_returned_id(monkeypatch, operation):
    row = _listing(url="https://www.avito.ru/krasnoyarsk/part_8386499450")
    data = row if operation == "read" else {"listings": [row]}
    _install_response(monkeypatch, {"ok": True, "data": data})

    result = (
        avito_listings.avito_read_listing("8386499447")
        if operation == "read"
        else avito_listings.avito_search_listings("synthetic part")
    )

    expected = {"ok": False, "source": "avito", "error": "malformed_response"}
    if operation == "search":
        expected.update(provider_count=1, scanned_count=1, rejected_count=1, duplicate_count=0, unscanned_count=0)
    assert result == expected


def test_read_listing_preserves_known_target_fallback_for_missing_fields(monkeypatch):
    _install_response(monkeypatch, {"ok": True, "data": _listing(ad_id=None, url=None)})

    result = avito_listings.avito_read_listing("https://www.avito.ru/item/8386499447")

    assert result["ok"] is True
    assert result["listing"]["listing_id"] == "8386499447"
    assert result["listing"]["url"] == "https://www.avito.ru/item/8386499447"


def test_read_listing_accepts_avito_url_but_sends_only_id(monkeypatch):
    calls = _install_response(monkeypatch, {"ok": True, "data": _listing()})

    result = avito_listings.avito_read_listing(
        "https://www.avito.ru/krasnoyarsk/zapchasti_i_aksessuary/bamper_8386499447?utm_source=internal"
    )

    assert result["ok"] is True
    assert result["listing"]["url"] == "https://www.avito.ru/krasnoyarsk/zapchasti_i_aksessuary/bamper_8386499447"
    assert json.loads(calls[0][0].data) == {"ad_id": "8386499447"}


def test_read_listing_accepts_avito_url_with_id_in_final_path_segment(monkeypatch):
    calls = _install_response(monkeypatch, {"ok": True, "data": _listing()})

    result = avito_listings.avito_read_listing("https://www.avito.ru/item/8386499447")

    assert result["ok"] is True
    assert json.loads(calls[0][0].data) == {"ad_id": "8386499447"}


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/krasnoyarsk/part_8386499447",
        "https://avito.ru.evil.test/krasnoyarsk/part_8386499447",
        "https://user:pass@www.avito.ru/krasnoyarsk/part_8386499447",
        "https://www.avito.ru/krasnoyarsk/part_1HGCM82633A004352",
    ],
)
def test_read_listing_rejects_non_avito_or_sensitive_urls_before_network(monkeypatch, value):
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_read_listing(value)

    assert result["ok"] is False


def test_read_listing_dry_run_is_configuration_only(monkeypatch):
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_read_listing("8386499447", dry_run=True)

    assert result == {
        "ok": True,
        "source": "avito",
        "dry_run": True,
        "verification": "configuration_only",
        "request": {"listing_id": "8386499447"},
    }


def test_read_listing_maps_non_json_and_missing_title(monkeypatch):
    _install_response(monkeypatch, b"not-json")
    malformed = avito_listings.avito_read_listing("8386499447")
    assert malformed["error"] == "malformed_response"

    _install_response(monkeypatch, {"ok": True, "data": {"ad_id": "8386499447"}})
    missing_title = avito_listings.avito_read_listing("8386499447")
    assert missing_title["error"] == "malformed_response"


def test_read_listing_requires_provider_source_url_when_input_was_only_numeric_id(monkeypatch):
    _install_response(
        monkeypatch,
        {"ok": True, "data": {"ad_id": "8386499447", "title": "Bumper"}},
    )

    result = avito_listings.avito_read_listing("8386499447")

    assert result == {"ok": False, "source": "avito", "error": "malformed_response"}


def test_api_key_with_header_control_characters_is_rejected(monkeypatch):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-key\r\nX-Evil: yes")
    monkeypatch.setattr(avito_listings, "_open_request", lambda *_args, **_kwargs: pytest.fail("network call"))

    result = avito_listings.avito_search_listings("part")

    assert result == {"ok": False, "source": "avito", "error": "api_key_invalid"}


def test_current_detail_contract_preserves_condition_delivery_and_relative_publication(monkeypatch):
    row = _listing(
        condition="Б/у",
        params=[{"attribute_id": "condition", "name": "Состояние", "value": "Новое"}],
        parameters=[{"name": "Состояние", "value": "Б/у"}],
        delivery_available=True,
        delivery_text="Авито Доставка",
        delivery={"available": False, "label": "Доставка недоступна"},
        published_at=None,
        published_or_raised_text="Поднято сегодня в 10:00",
    )
    _install_response(monkeypatch, {"ok": True, "data": {"listing": row}})

    result = avito_listings.avito_read_listing("8386499447")

    assert result["ok"] is True
    listing = result["listing"]
    assert listing["condition"] == "Новое"
    assert listing["delivery"] == {"available": True, "label": "Авито Доставка"}
    assert listing["published_at"] is None
    assert listing["published_or_raised_text"] == "Поднято сегодня в 10:00"
    assert listing["status"] == "lead"
    assert listing["fitment_confirmed"] is False
    assert listing["availability_confirmed"] is False


@pytest.mark.parametrize("unknown", [None, "", False, [], {}])
def test_authoritative_current_condition_does_not_resurrect_a_legacy_condition(unknown):
    row = _listing(params=[{"name": "Состояние", "value": unknown}], condition="Новое")
    listing = avito_listings._normalize_listing(row)
    assert listing is not None
    assert listing["condition"] is None


@pytest.mark.parametrize(
    ("current", "legacy", "text", "expected"),
    [
        (False, {"available": True, "label": "Авито Доставка"}, None, {"available": False, "label": None}),
        (True, {"available": False, "label": "Недоступна"}, None, {"available": True, "label": None}),
        (True, {"available": True, "label": "Доставка"}, None, {"available": True, "label": "Доставка"}),
        (False, {"available": False, "label": "Недоступна"}, None, {"available": False, "label": "Недоступна"}),
        (False, None, "Недоступна", {"available": False, "label": "Недоступна"}),
        (None, {"available": False, "label": "Недоступна"}, None, {"available": False, "label": "Недоступна"}),
        (None, None, "Подробности доставки", {"available": None, "label": "Подробности доставки"}),
        (None, None, None, None),
    ],
)
def test_current_delivery_preserves_false_unknown_and_compatible_legacy_labels(current, legacy, text, expected):
    row = _listing(delivery_available=current, delivery=legacy, delivery_text=text)
    listing = avito_listings._normalize_listing(row)
    assert listing is not None
    assert listing["delivery"] == expected


@pytest.mark.parametrize(
    ("description", "snippet", "expected_text", "expected_source"),
    [
        ("Полное описание", "Краткое описание", "Полное описание", "description"),
        (None, "<b>03C115561H</b> +7 999 123-45-67", "03C115561H [redacted]", "description_snippet"),
        ("   ", "Краткое описание", "Краткое описание", "description_snippet"),
        ([], "Краткое описание", "Краткое описание", "description_snippet"),
        (None, None, "", None),
    ],
)
def test_description_current_snippet_fallback_has_provenance(description, snippet, expected_text, expected_source):
    listing = avito_listings._normalize_listing(_listing(description=description, description_snippet=snippet))
    assert listing is not None
    assert listing["description"] == expected_text
    assert listing["description_source"] == expected_source


def test_search_limit_counts_only_accepted_unique_rows(monkeypatch):
    second = _listing(ad_id="8386499450", url="https://www.avito.ru/item/8386499450")
    later = _listing(ad_id="8386499451", url="https://www.avito.ru/item/8386499451")
    rows = [{"title": "Неполная строка"}, _listing(), _listing(), second, later]
    calls = _install_response(monkeypatch, {"ok": True, "data": {"listings": rows}})

    result = avito_listings.avito_search_listings("03C115561H", limit=2)

    assert result["ok"] is True
    assert [listing["listing_id"] for listing in result["listings"]] == ["8386499447", "8386499450"]
    assert result["count"] == 2
    assert {
        key: result[key]
        for key in ("provider_count", "scanned_count", "rejected_count", "duplicate_count", "unscanned_count")
    } == {
        "provider_count": 5,
        "scanned_count": 4,
        "rejected_count": 1,
        "duplicate_count": 1,
        "unscanned_count": 1,
    }
    assert len(calls) == 1


def test_limit_one_can_return_a_valid_row_after_a_malformed_first_row(monkeypatch):
    calls = _install_response(monkeypatch, {"ok": True, "data": {"listings": [None, _listing()]}})
    result = avito_listings.avito_search_listings("03C115561H", limit=1)
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["scanned_count"] == 2
    assert result["rejected_count"] == 1
    assert len(calls) == 1


def test_search_does_not_scan_beyond_the_provider_page_bound(monkeypatch):
    calls = _install_response(monkeypatch, {"ok": True, "data": {"listings": [None] * 50 + [_listing()]}})
    result = avito_listings.avito_search_listings("03C115561H", limit=1)
    assert result == {
        "ok": False,
        "source": "avito",
        "error": "malformed_response",
        "provider_count": 51,
        "scanned_count": 50,
        "rejected_count": 50,
        "duplicate_count": 0,
        "unscanned_count": 1,
    }
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["search", "read_id", "read_url"])
def test_listing_slug_and_numeric_id_do_not_form_a_false_vin(monkeypatch, operation):
    url = "https://www.avito.ru/krasnoyarsk/zapchasti_i_aksessuary/bamper_toyota_camry_8386499447"
    row = _listing(url=url)
    data = {"listings": [row]} if operation == "search" else {"listing": row}
    calls = _install_response(monkeypatch, {"ok": True, "data": data})
    if operation == "search":
        result = avito_listings.avito_search_listings("03C115561H")
        listing = result["listings"][0]
    else:
        result = avito_listings.avito_read_listing(url if operation == "read_url" else "8386499447")
        listing = result["listing"]
    assert result["ok"] is True
    assert listing["url"] == url
    assert listing["listing_id"] == "8386499447"
    assert len(calls) == 1


def test_numeric_listing_id_is_not_interpreted_as_a_phone_number(monkeypatch):
    listing_id = "89991112233"
    calls = _install_response(
        monkeypatch,
        {"ok": True, "data": _listing(ad_id=listing_id, url=f"https://www.avito.ru/item/{listing_id}")},
    )
    result = avito_listings.avito_read_listing(listing_id)
    assert result["ok"] is True
    assert result["listing"]["listing_id"] == listing_id
    assert json.loads(calls[0][0].data) == {"ad_id": listing_id}


# Expected classifications follow ReefAPI's documented global error contract.
_DOCUMENTED_ERROR_CASES = [
    (400, "MISSING_PARAM", "request_rejected", False),
    (400, "INVALID_PARAM", "request_rejected", False),
    (401, "AUTH_FAILED", "authentication_failed", False),
    (402, "QUOTA_EXCEEDED", "quota_exceeded", False),
    (404, "NOT_FOUND", "listing_not_found", False),
    (429, "RATE_LIMITED", "rate_limited", True),
    (502, "TARGET_BLOCKED", "source_blocked", True),
    (502, "PARSE_ERROR", "provider_parse_error", False),
    (503, "DISABLED", "provider_disabled", False),
    (504, "UPSTREAM_TIMEOUT", "provider_timeout", True),
    (500, "INTERNAL", "provider_unavailable", True),
]


@pytest.mark.parametrize(("status", "code", "error", "retryable"), _DOCUMENTED_ERROR_CASES)
@pytest.mark.parametrize("transport", ["json", "http_error"])
def test_documented_errors_remain_distinct_and_never_trigger_a_hidden_retry(
    monkeypatch, status, code, error, retryable, transport
):
    payload = {"ok": False, "error": {"code": code, "message": "password=private-error-value; parts@example.org"}}
    if transport == "json":
        calls = _install_response(monkeypatch, payload)
        actual_status = 200
        body = None
    else:
        monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
        calls = []
        body = io.BytesIO(json.dumps(payload).encode())

        def fail_request(request, timeout):
            calls.append((request, timeout))
            raise HTTPError("https://api.reefapi.com/avito/v1/listing", status, "private-error-value", {}, body)

        monkeypatch.setattr(avito_listings, "_open_request", fail_request)
        actual_status = status
    result = avito_listings.avito_read_listing("8386499447")
    assert result == {
        "ok": False,
        "source": "avito",
        "error": error,
        "provider_code": code,
        "http_status": actual_status,
        "retryable": retryable,
    }
    assert len(calls) == 1
    assert "private-error-value" not in repr(result)
    assert "parts@example.org" not in repr(result)
    assert "reef-secret-test-key" not in repr(result)
    if body is not None:
        assert body.closed


@pytest.mark.parametrize(
    ("code", "retryable", "expected"),
    [("TARGET_BLOCKED", False, False), ("PARSE_ERROR", True, True), ("QUOTA_EXCEEDED", "true", False)],
)
def test_only_a_real_boolean_provider_retryable_value_overrides_the_documented_default(
    monkeypatch, code, retryable, expected
):
    calls = _install_response(monkeypatch, {"ok": False, "error": {"code": code, "retryable": retryable}})
    result = avito_listings.avito_search_listings("03C115561H")
    assert result["retryable"] is expected
    assert len(calls) == 1


@pytest.mark.parametrize("code", ["UNKNOWN_SAFE_CODE", "api_key=private-error-value", ["QUOTA_EXCEEDED"], None])
def test_unknown_provider_codes_and_retry_claims_are_not_returned(monkeypatch, code):
    _install_response(
        monkeypatch, {"ok": False, "error": {"code": code, "retryable": True, "message": "private-error-value"}}
    )
    result = avito_listings.avito_search_listings("03C115561H")
    assert result == {
        "ok": False,
        "source": "avito",
        "error": "provider_error",
        "provider_code": None,
        "http_status": 200,
        "retryable": False,
    }


@pytest.mark.parametrize(
    "body",
    [b"not-json password=private-error-value", b"[]", b"x" * 64_001, b'{"ok":true,"error":{"code":"AUTH_FAILED"}}'],
)
def test_bad_http_error_bodies_do_not_hide_a_useful_status_or_leak_payload(monkeypatch, body):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    stream = io.BytesIO(body)

    def fail_request(_request, timeout):
        raise HTTPError("https://api.reefapi.com/avito/v1/listing", 402, "private-error-value", {}, stream)

    monkeypatch.setattr(avito_listings, "_open_request", fail_request)
    result = avito_listings.avito_read_listing("8386499447")
    assert result == {
        "ok": False,
        "source": "avito",
        "error": "quota_exceeded",
        "provider_code": None,
        "http_status": 402,
        "retryable": False,
    }
    assert "private-error-value" not in repr(result)
    assert stream.closed


@pytest.mark.parametrize(
    ("exception", "error"),
    [
        (URLError(TimeoutError("private-error-value")), "provider_timeout"),
        (URLError("private-error-value"), "provider_unavailable"),
    ],
)
def test_transport_errors_have_safe_distinct_causes_without_retries(monkeypatch, exception, error):
    monkeypatch.setenv("REEFAPI_API_KEY", "reef-secret-test-key")
    calls = []

    def fail_request(_request, timeout):
        calls.append(timeout)
        raise exception

    monkeypatch.setattr(avito_listings, "_open_request", fail_request)
    result = avito_listings.avito_search_listings("03C115561H")
    assert result["error"] == error
    assert result["http_status"] is None
    assert result["provider_code"] is None
    assert result["retryable"] is True
    assert "private-error-value" not in repr(result)
    assert calls == [30.0]
