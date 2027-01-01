from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
import json
import math
import re
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request
from zoneinfo import ZoneInfo

from .config import normalize_store_api_url
from .store_api import _open_response


STORE_ANALYTICS_FORMAT = "store_analytics_report_v1"
STORE_ANALYTICS_TIMEZONE = ZoneInfo("Asia/Krasnoyarsk")
STORE_ANALYTICS_PATH = "/analytics/report"
STORE_ANALYTICS_MAX_RESPONSE_BYTES = 256 * 1024
_FIXED_PERIOD_DAYS = {"yesterday": 1, "last_7_days": 7, "last_30_days": 30}
STORE_ANALYTICS_PERIODS = frozenset({"auto", "today", "custom", *_FIXED_PERIOD_DAYS})
_SUMMARY_FIELDS = (
    "visitors",
    "sessions",
    "pageViews",
    "engagedSessions",
    "averageEngagedSeconds",
    "medianEngagedSeconds",
    "searches",
    "zeroResultSearches",
    "zeroResultRate",
    "cartAdditions",
    "quoteSubmissions",
    "orders",
    "meaningfulClicks",
)
_FUNNEL_FIELDS = (
    "productViewSessions",
    "cartSessions",
    "quoteOrOrderSessions",
    "orderSessions",
    "viewToCartRate",
    "cartToQuoteOrOrderRate",
    "cartToOrderRate",
    "viewToOrderRate",
)
_FORBIDDEN_RESPONSE_KEYS = frozenset(
    {
        "analytics_events",
        "events",
        "raw_events",
        "rawevents",
        "event_name",
        "occurred_at",
        "ip",
        "ip_address",
        "user_agent",
        "visitor_id",
        "visitorid",
        "session_id",
        "sessionid",
        "customer_id",
        "account_id",
        "email",
        "phone",
        "vin",
        "query",
        "form_data",
    }
)


def urlopen(request: Request, timeout: float, *, maximum: int = STORE_ANALYTICS_MAX_RESPONSE_BYTES):
    """Use the owning Store transport's total deadline, capacity and no-redirect policy."""

    return _open_response(
        request,
        timeout=timeout,
        deadline=monotonic() + timeout,
        maximum=maximum,
        error_maximum=4096,
    )


def get_store_analytics_report(
    *,
    api_url: str,
    read_token: str,
    query: str = "",
    period: str = "auto",
    date_from: str | None = None,
    date_to: str | None = None,
    top_limit: int = 10,
    timeout: float = 8.0,
    max_response_bytes: int = STORE_ANALYTICS_MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Read one bounded aggregate report; never return backend errors or raw events."""

    configured_url = str(api_url or "").strip()
    token = str(read_token or "").strip()
    if not configured_url or not token:
        return _error("store_analytics_not_configured")
    normalized_url = normalize_store_api_url(configured_url)
    if not normalized_url:
        return _error("store_analytics_url_invalid", status="blocked")
    try:
        request_body = _build_request(
            query=query,
            period=period,
            date_from=date_from,
            date_to=date_to,
            top_limit=top_limit,
        )
    except ValueError as exc:
        return _error(str(exc), status="blocked")

    body = json.dumps(request_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = Request(
        f"{normalized_url}{STORE_ANALYTICS_PATH}",
        data=body,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "AutostopManager/analytics",
        },
        method="POST",
    )
    try:
        maximum = max(1024, int(max_response_bytes))
        with urlopen(request, timeout=max(0.1, min(float(timeout), 30.0)), maximum=maximum) as response:
            raw = response.read(maximum + 1)
    except HTTPError as exc:
        return _error(f"store_analytics_http_{int(exc.code)}")
    except (TimeoutError, URLError, OSError):
        return _error("store_analytics_unavailable")
    if len(raw) > max_response_bytes:
        return _error("store_analytics_response_too_large")
    try:
        payload = json.loads(raw.decode("utf-8"))
        report = _allowlisted_report(payload, request_body)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, OverflowError):
        return _error("store_analytics_response_invalid")
    return report


def _build_request(
    *,
    query: str,
    period: str,
    date_from: str | None,
    date_to: str | None,
    top_limit: int,
) -> dict[str, Any]:
    normalized_period = str(period or "auto").strip().casefold()
    if normalized_period not in STORE_ANALYTICS_PERIODS:
        raise ValueError("store_analytics_period_invalid")
    window = None
    if normalized_period == "auto":
        if date_from is not None or date_to is not None:
            raise ValueError("store_analytics_dates_only_for_custom")
        selected = _period_from_query(query)
        if isinstance(selected, tuple):
            normalized_period, window = "custom", selected
        else:
            normalized_period = selected
    try:
        limit = max(1, min(int(top_limit), 20))
    except (TypeError, ValueError) as exc:
        raise ValueError("store_analytics_top_limit_invalid") from exc
    result: dict[str, Any] = {
        "period": normalized_period,
        "comparePrevious": True,
        "topLimit": limit,
    }
    if window is not None:
        result.update({"startAt": window[0].isoformat(), "endAt": window[1].isoformat()})
    elif normalized_period == "custom":
        if not date_from or not date_to:
            raise ValueError("store_analytics_custom_dates_required")
        try:
            start_date = date.fromisoformat(str(date_from))
            end_date = date.fromisoformat(str(date_to))
        except ValueError as exc:
            raise ValueError("store_analytics_custom_dates_invalid") from exc
        if start_date > end_date or (end_date - start_date).days >= 62:
            raise ValueError("store_analytics_custom_range_invalid")
        start_at = datetime.combine(start_date, time.min, tzinfo=STORE_ANALYTICS_TIMEZONE)
        try:
            end_at = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=STORE_ANALYTICS_TIMEZONE)
            # Store queries the preceding interval too, with both bounds converted to UTC.
            (start_at - (end_at - start_at)).astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("store_analytics_custom_range_invalid") from exc
        result.update({"startAt": start_at.isoformat(), "endAt": end_at.isoformat()})
    elif date_from is not None or date_to is not None:
        raise ValueError("store_analytics_dates_only_for_custom")
    return result


def _period_from_query(query: str) -> str | tuple[datetime, datetime]:
    text = " ".join(str(query or "").casefold().split())
    # A named date or several periods require explicit bounds, never a best-effort preset.
    dates = (
        r"\b(?:\d{1,4}[./-]\d{1,2}|(?:январ|феврал|апрел|июн|июл|сентябр|октябр|ноябр|декабр)[ьяе]"
        r"|(?:март|август)[ае]?|ма[йяе]|год[ау]?|лет)\b"
    )
    markers = re.findall(r"\b(?:сегодня|вчера|позавчера|недел|месяц|\d+\s*(?:дн|сут|день))", text)
    if re.search(dates, text) or len(markers) > 1:
        raise ValueError("store_analytics_custom_dates_required")

    now = datetime.now(STORE_ANALYTICS_TIMEZONE)
    today = datetime.combine(now.date(), time.min, tzinfo=STORE_ANALYTICS_TIMEZONE)
    if re.search(r"\bпозавчера", text):
        return today - timedelta(days=2), today - timedelta(days=1)
    if re.search(r"\bвчера", text):
        return "yesterday"

    calendar = re.search(r"\b(прошл\w+|предыдущ\w+|текущ\w+|этот|эту|с начала) (недел\w+|месяц\w*)\b", text)
    if calendar:
        week = calendar[2].startswith("недел")
        start = today - timedelta(days=today.weekday()) if week else today.replace(day=1)
        if calendar[1].startswith(("прошл", "предыдущ")):
            previous = start - timedelta(days=7) if week else (start - timedelta(days=1)).replace(day=1)
            return previous, start
        if start == now:
            raise ValueError("store_analytics_custom_range_invalid")
        return start, now

    count = re.search(r"\b(\d+|два|две|семь|тридцать)\s*(день|дня|дней|дн|сутки|суток|недел[яиюь])\b", text)
    if count:
        days = {"две": 2, "два": 2, "семь": 7, "тридцать": 30}.get(count[1])
        if days is None:
            days = int(count[1]) if len(count[1]) <= 2 else 0
        if count[2].startswith("недел"):
            days *= 7
        if not 1 <= days <= 62:
            raise ValueError("store_analytics_custom_range_invalid")
        if days not in (7, 30):
            return now - timedelta(days=days), now
        return f"last_{days}_days"
    if re.search(r"\bнедел[яюе]\b", text):
        return "last_7_days"
    if re.search(r"\bмесяц\b", text):
        return "last_30_days"
    if re.search(r"\b(?:недел\w+|месяц\w+|суток|дней)\b", text):
        raise ValueError("store_analytics_custom_dates_required")
    return "today"


def _allowlisted_report(payload: Any, request: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("schema") != STORE_ANALYTICS_FORMAT:
        raise ValueError("unexpected analytics schema")
    if _contains_forbidden_key(payload):
        raise ValueError("analytics response contains raw or private fields")
    if payload.get("timezone") != "Asia/Krasnoyarsk":
        raise ValueError("unexpected analytics timezone")
    meta = payload.get("meta")
    if (
        not isinstance(meta, dict)
        or meta.get("aggregatedOnly") is not True
        or meta.get("rawEventsIncluded") is not False
    ):
        raise ValueError("analytics response is not aggregate-only")
    summary = _number_map(payload.get("summary"), _SUMMARY_FIELDS)
    funnel = _number_map(payload.get("funnel"), _FUNNEL_FIELDS)
    period = _period(payload.get("period"))
    previous_period = _period(payload.get("previousPeriod"))
    if payload.get("periodPreset") != request["period"]:
        raise ValueError("unexpected analytics preset")
    start, previous_start, end = _validate_periods(period, previous_period, request)
    retention = meta.get("retentionDays")
    if type(retention) is not int or retention <= 0:
        raise ValueError("invalid analytics retention")
    comparison = _comparison(payload.get("comparison"))
    # Rolling reports end at Store's own clock. A later read would shorten the 60-day boundary.
    reference = datetime.now(UTC) if request["period"] in ("custom", "yesterday") else end
    warning = None
    if (reference - start).total_seconds() > retention * 86400:
        warning = "period_starts_before_retention"
    elif (reference - previous_start).total_seconds() > retention * 86400:
        warning = "previous_period_starts_before_retention"
    return {
        "ok": bool(payload.get("ok")),
        "format": STORE_ANALYTICS_FORMAT,
        "status": "completed" if payload.get("ok") else "failed",
        "timezone": "Asia/Krasnoyarsk",
        "periodPreset": request["period"],
        "period": period,
        "previousPeriod": previous_period,
        "summary": summary,
        "topPages": _top_pages(payload.get("topPages")),
        "topProducts": _top_products(payload.get("topProducts")),
        "clicks": _clicks(payload.get("clicks")),
        "funnel": funnel,
        "comparison": {} if warning else comparison,
        "meta": {
            "aggregatedOnly": True,
            "rawEventsIncluded": False,
            "retentionDays": retention,
            **({"retentionWarning": warning} if warning else {}),
            "engagedTimeUnit": "seconds_per_session",
            "source": "autostop_store_aggregate_api",
        },
    }


def _contains_forbidden_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).casefold()
            if normalized in _FORBIDDEN_RESPONSE_KEYS:
                return True
            if _contains_forbidden_key(item):
                return True
    elif isinstance(value, list):
        return any(_contains_forbidden_key(item) for item in value)
    return False


def _period(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("invalid analytics period")
    start = _safe_text(value.get("start"), 64)
    end = _safe_text(value.get("end"), 64)
    if not start or not end:
        raise ValueError("incomplete analytics period")
    return {"start": start, "end": end}


def _validate_periods(
    period: dict[str, str] | None,
    previous_period: dict[str, str] | None,
    request: dict[str, Any],
) -> tuple[datetime, datetime, datetime]:
    if period is None or previous_period is None:
        raise ValueError("analytics comparison period is missing")
    try:
        current_start = datetime.fromisoformat(period["start"])
        current_end = datetime.fromisoformat(period["end"])
        previous_start = datetime.fromisoformat(previous_period["start"])
        previous_end = datetime.fromisoformat(previous_period["end"])
    except ValueError as exc:
        raise ValueError("invalid analytics period timestamp") from exc
    values = (current_start, current_end, previous_start, previous_end)
    if any(value.tzinfo is None for value in values):
        raise ValueError("analytics period timezone is missing")
    current_duration = current_end - current_start
    previous_duration = previous_end - previous_start
    if previous_end != current_start or current_duration <= timedelta(0) or current_duration != previous_duration:
        raise ValueError("analytics comparison periods must be consecutive and equal")

    preset = request["period"]
    if preset == "custom":
        expected = datetime.fromisoformat(request["startAt"]), datetime.fromisoformat(request["endAt"])
        if (current_start, current_end) != expected:
            raise ValueError("unexpected custom analytics dates")
        return current_start, previous_start, current_end
    if preset in ("today", "yesterday") and current_start.astimezone(STORE_ANALYTICS_TIMEZONE).time() != time.min:
        raise ValueError("analytics day must start at local midnight")
    if preset == "today":
        if current_duration > timedelta(days=1):
            raise ValueError("analytics interval exceeds one day")
    elif current_duration != timedelta(days=_FIXED_PERIOD_DAYS[preset]):
        raise ValueError("unexpected analytics duration")
    return current_start, previous_start, current_end


def _number_map(value: Any, fields: tuple[str, ...]) -> dict[str, int | float]:
    if not isinstance(value, dict):
        raise ValueError("invalid analytics metric group")
    return {field: _number(value.get(field)) for field in fields}


def _top_pages(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("invalid top pages")
    return [
        {"path": _safe_text(item.get("path"), 240), "views": _integer(item.get("views"))}
        for item in value[:20]
        if isinstance(item, dict)
    ]


def _top_products(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("invalid top products")
    return [
        {
            "productId": _safe_text(item.get("productId"), 512),
            "name": _safe_text(item.get("name"), 300) or None,
            "sku": _safe_text(item.get("sku"), 80) or None,
            "views": _integer(item.get("views")),
            "cartAdditions": _integer(item.get("cartAdditions")),
        }
        for item in value[:20]
        if isinstance(item, dict)
    ]


def _clicks(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("invalid clicks")
    return [
        {
            "event": _safe_text(item.get("event"), 32),
            "label": _safe_text(item.get("label"), 120),
            "count": _integer(item.get("count")),
        }
        for item in value[:20]
        if isinstance(item, dict)
    ]


def _comparison(value: Any) -> dict[str, dict[str, int | float | None]]:
    if not isinstance(value, dict):
        raise ValueError("invalid analytics comparison")
    allowed = {*_SUMMARY_FIELDS, *_FUNNEL_FIELDS}
    result: dict[str, dict[str, int | float | None]] = {}
    for field in allowed:
        item = value.get(field)
        if not isinstance(item, dict):
            continue
        result[field] = {
            key: None if item.get(key) is None else _number(item.get(key))
            for key in ("current", "previous", "delta", "percentChange", "deltaPercentagePoints")
            if key in item
        }
    return result


def _number(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("analytics metric must be numeric")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("analytics metric must be finite")
    return value


def _integer(value: Any) -> int:
    number = _number(value)
    return int(number)


def _safe_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("analytics text field must be a string")
    return value[:limit]


def _error(code: str, *, status: str = "failed") -> dict[str, Any]:
    return {
        "ok": False,
        "format": STORE_ANALYTICS_FORMAT,
        "status": status,
        "error": {"code": str(code)},
        "warnings": [str(code)],
        "meta": {
            "aggregatedOnly": True,
            "rawEventsIncluded": False,
            "source": "autostop_store_aggregate_api",
        },
    }
