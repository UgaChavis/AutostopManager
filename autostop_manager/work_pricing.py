from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

from .automotive_contracts import finite_number
from .config import get_db_path
from .work_operation_matching import OperationMatcher
from .work_pricing_research import (
    _dedupe_quote_rows,
    _normalize_price_spaces,
    _observation_location,
    _parse_bool,
    _source_identity,
    collect_public_work_pricing_research,
    legacy_work_evidence_row,
)

ROUNDING_STEP_RUB = 100
KRASNOYARSK_MARKUP = 1.45
SAINT_PETERSBURG_MARKUP = 1.15
AUTOSTOP_LABOR_RATE_RUB_PER_HOUR = 4_000
MIN_CONFIDENT_QUOTES = 3
MIN_INDEPENDENT_QUOTE_SOURCES = 2
MAX_WORK_ITEMS = 20
MAX_WORK_ITEM_CHARS = 240
MAX_QUOTE_ROWS = 100
MAX_LABOR_TIME_ROWS = 100
LABOR_EXPERIENCE_SCHEMA = "autostop_service_labor_experience_v1"

COMMON_OPERATION_WORDS = {
    "замена",
    "поменять",
    "поменял",
    "снять",
    "снятие",
    "установка",
    "установить",
    "ремонт",
    "работа",
    "работы",
    "работ",
    "по",
    "и",
    "или",
    "перед",
    "зад",
    "лев",
    "прав",
    "передний",
    "передняя",
    "задний",
    "задняя",
}

SAFETY_CONTEXT_BY_CATEGORY: dict[str, list[str]] = {
    "steering": ["vin_or_chassis", "exact_operation", "labor_only_public_quotes"],
    "brakes": ["vin_or_chassis", "exact_operation", "labor_only_public_quotes"],
    "suspension": ["vin_or_chassis", "exact_operation", "labor_only_public_quotes"],
    "drivetrain": ["vin_or_chassis", "exact_operation", "labor_only_public_quotes"],
    "transmission": ["vin_or_chassis", "transmission_code", "exact_operation", "labor_only_public_quotes"],
    "engine": ["vin_or_chassis", "engine", "exact_operation", "labor_only_public_quotes"],
    "srs_adas_hv": ["vin_or_chassis", "oem_service_source_check", "exact_operation", "labor_only_public_quotes"],
}


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.casefold()).strip()


def _source_count(rows: list[dict[str, Any]]) -> int:
    """Fold source labels while preserving explicit scheme:// URI identities."""
    sources: set[str] = set()
    for row in rows:
        source = str(row.get("source") or "").strip()
        if source:
            sources.add(_source_identity(source, normalize_whitespace=True))
    return len(sources)


def _normalize_key(value: str | None) -> str:
    text = _clean_text(value)
    return re.sub(r"[^a-z0-9а-яё]+", "_", text).strip("_")


def _pricing_region(value: str | None) -> str | None:
    """Require a city label. A street, a region or a list is not a local quote."""
    labels = [part.strip() for part in _clean_text(value).split(",")]
    countries = {"рф", "россия", "российская федерация", "russia", "ru"}
    places = [part for part in labels if part not in countries]
    territory = {"красноярский край", "krasnoyarsk krai"}
    cities = [part for part in places if part not in territory]
    if len(cities) != 1:
        return None
    city = re.sub(r"^(?:г\. *|г |город )", "", cities[0])
    if city in {"красноярск", "krasnoyarsk"}:
        return "krasnoyarsk"
    if len(places) == 1 and re.fullmatch(r"спб|санкт[ _‐‑–-]?петербург|(?:saint|st\.?)[ _‐‑–-]?petersburg", city):
        return "saint_petersburg"
    return None


def _as_text_list(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in value if str(item).strip()]


def _identifier_variants(*values: Any) -> list[str]:
    variants: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        compact = re.sub(r"[^A-Za-z0-9А-Яа-я]+", "", text).upper()
        for item in (text, text.upper(), text.casefold(), compact, compact.casefold()):
            if item and len(item) >= 6:
                variants.add(item)
    return sorted(variants, key=len, reverse=True)


def _redact_identifier(value: Any) -> str:
    compact = re.sub(r"[^A-Za-z0-9А-Яа-я]+", "", str(value or "")).upper()
    if not compact:
        return ""
    if len(compact) <= 6:
        return f"{compact[:2]}***"
    return f"{compact[:3]}***{compact[-3:]}"


def _replace_identifiers(
    value: Any, identifiers: list[str], replacement: str, *, normalize_whitespace: bool = True
) -> Any:
    if isinstance(value, dict):
        return {
            _replace_identifiers(
                key, identifiers, replacement, normalize_whitespace=normalize_whitespace
            ): _replace_identifiers(child, identifiers, replacement, normalize_whitespace=normalize_whitespace)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [
            _replace_identifiers(child, identifiers, replacement, normalize_whitespace=normalize_whitespace)
            for child in value
        ]
    if not isinstance(value, str):
        return value
    text = value
    if identifiers:
        pattern = "|".join(re.escape(identifier) for identifier in identifiers)
        text = re.sub(pattern, lambda _match: replacement, text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip() if normalize_whitespace else text


def _public_vehicle_context(vehicle_context: dict[str, Any]) -> dict[str, Any]:
    identifiers = _identifier_variants(vehicle_context.get("vin"), vehicle_context.get("chassis"))
    public = dict(vehicle_context)
    for key in ("vehicle", "make", "model", "engine", "transmission"):
        public[key] = _replace_identifiers(public.get(key), identifiers, "[REDACTED_IDENTIFIER]")
    if vehicle_context.get("vin"):
        public["vin"] = _redact_identifier(vehicle_context.get("vin"))
    if vehicle_context.get("chassis"):
        public["chassis"] = _redact_identifier(vehicle_context.get("chassis"))
    year = public.get("year")
    if isinstance(year, int) and not isinstance(year, bool) and str(year) in identifiers:
        public["year"] = "[REDACTED_IDENTIFIER]"
    return public


def _research_vehicle_context(vehicle_context: dict[str, Any]) -> dict[str, Any]:
    identifiers = _identifier_variants(vehicle_context.get("vin"), vehicle_context.get("chassis"))
    public = dict(vehicle_context)
    public["vin"] = None
    public["chassis"] = None
    year = public.get("year")
    if isinstance(year, int) and not isinstance(year, bool) and str(year) in identifiers:
        public["year"] = ""
    return _replace_identifiers(public, identifiers, "")


def _operation_category(text: str) -> str:
    if any(token in text for token in ("рейк", "рулев", "руль", "steering", "rack")):
        return "steering"
    if any(token in text for token in ("мехатрон", "dsg", "s tronic", "акпп", "кпп", "короб", "transmission")):
        return "transmission"
    if any(token in text for token in ("тормоз", "brake")):
        return "brakes"
    if any(token in text for token in ("подвес", "амортиз", "стойк", "опорн", "рычаг", "сайлент", "suspension")):
        return "suspension"
    if any(token in text for token in ("шрус", "привод", "пыльник", "cv joint", "driveshaft")):
        return "drivetrain"
    if any(token in text for token in ("двигател", "мотор", "грм", "engine")):
        return "engine"
    if any(token in text for token in ("srs", "airbag", "подушк", "adas", "камера", "радар", "hv", "высоковольт")):
        return "srs_adas_hv"
    if any(token in text for token in ("диагност", "провер", "scan", "скан")):
        return "diagnostics"
    return "general"


def _canonical_operation(raw: str) -> str:
    text = _clean_text(raw)
    if not text:
        return ""
    if "опорн" in text and any(token in text for token in ("подшип", "стойк", "амортиз")):
        return "замена опорных подшипников передних стоек"
    if "рычаг" in text and any(token in text for token in ("перед", "сайлент", "перепресс")):
        return "замена передних рычагов с перепрессовкой сайлентблоков"
    if "вентил" in text and any(token in text for token in ("радиатор", "кассет", "охлажд")):
        return "замена кассеты вентиляторов радиатора"
    if "пыльник" in text and "шрус" in text:
        return "замена пыльника переднего ШРУС"
    if "мехатрон" in text and any(token in text for token in ("dsg", "s tronic", "0am", "0cw", "02e", "0d9", "0gc")):
        return "замена мехатроника DSG"
    if "мехатрон" in text:
        return "замена мехатроника КПП"
    if "рейк" in text and any(token in text for token in ("рулев", "руль", "rack")):
        return "замена рулевой рейки"
    if "рейк" in text and any(token in text for token in ("помен", "замен", "сня", "установ")):
        return "замена рулевой рейки"
    if any(token in text for token in ("диагност", "провер", "scan", "скан")):
        if any(token in text for token in ("ходов", "подвес")):
            return "диагностика подвески"
        if any(token in text for token in ("акпп", "кпп", "dsg", "короб", "transmission")):
            return "диагностика трансмиссии"
        return "диагностика"
    return text


def _significant_tokens(value: str) -> set[str]:
    tokens = set(re.findall(r"[a-z0-9а-яё]{3,}", _clean_text(value)))
    return {token for token in tokens if token not in COMMON_OPERATION_WORDS}


def _load_labor_experience(path: Path | None = None) -> dict[str, Any] | None:
    """Read optional aggregates beside the persistent Manager database."""

    try:
        if path is None:
            data_root = get_db_path().parent
            private_root = data_root / "private_knowledge"
            resolved_private_root = private_root.resolve()
            path = private_root / "service_labor_experience.json"
            if not resolved_private_root.is_relative_to(data_root) or not path.resolve().is_relative_to(
                resolved_private_root
            ):
                return None
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != LABOR_EXPERIENCE_SCHEMA:
        return None
    return payload


def _find_labor_experience(
    operation_name: str,
    snapshot: dict[str, Any] | None,
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    if not snapshot:
        return []
    canonical = _canonical_operation(operation_name)
    operation_key = _normalize_key(canonical)
    query_tokens = _significant_tokens(canonical)
    matches: list[tuple[float, dict[str, Any]]] = []
    for row in snapshot.get("labor_baselines") or []:
        if not isinstance(row, dict):
            continue
        row_name = str(row.get("operation_name") or "")
        row_canonical = _canonical_operation(row_name)
        if row.get("operation_key") == operation_key or row_canonical == canonical:
            score = 1.0
        else:
            row_tokens = _significant_tokens(row_canonical)
            union = query_tokens | row_tokens
            score = len(query_tokens & row_tokens) / len(union) if union else 0.0
            if row.get("category") == _operation_category(canonical):
                score += 0.1
        if score >= 0.45:
            match = dict(row)
            match["match_score"] = round(min(score, 1.0), 3)
            matches.append((score, match))
    matches.sort(key=lambda item: (-item[0], -int(item[1].get("sample_count") or 0)))
    return [row for _, row in matches[: max(0, limit)]]


def _number_text_pattern(text: str, legacy_pattern: str) -> str | None:
    exponent_markers = list(re.finditer(r"(?<=[\d.])[eE]", text))
    if not exponent_markers:
        return legacy_pattern
    exponent_pattern = re.compile(r"[+-]?\d+")
    for marker in exponent_markers:
        exponent = exponent_pattern.match(text, marker.end())
        if exponent is None:
            return None
        end = exponent.end()
        if end < len(text) and text[end] in ".eE_":
            return None
    # Exponents belong to the numeric atom. Boundaries prevent backtracking
    # into its mantissa or restarting at an exponent's digits.
    return rf"(?<![\d.eE])(?:{legacy_pattern})(?:[eE][+-]?\d+)?(?![\d.eE])"


# Parse the whole field so a range or rate cannot supply a fixed quote.
_FIXED_QUOTE_PRICE = re.compile(
    r"(?:(?:(?:цена|стоимость)(?: работы?)?|(?:только )?работа|итого|всего) *[:=]? *)?"
    r"(?:(?:₽|ru[br]) *)?"
    r"\+? *(?P<amount>(?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d+)?(?:e[+-]?\d+)?)"
    r"(?: *(?:₽|р(?:уб(?:ль|ля|лей)?)?\.?|ru[br]))?"
    r"(?:,? *(?:за работу|только работа|без запчастей))?",
    re.I,
)


def _coerce_price(value: Any) -> int | None:
    if isinstance(value, str):
        match = _FIXED_QUOTE_PRICE.fullmatch(_normalize_price_spaces(value).strip())
        if not match:
            return None
        value = match["amount"].replace(" ", "")
    number = finite_number(value)
    if number is None:
        return None
    price = round(number)
    return price if price > 0 else None


def _coerce_first_price(*values: Any) -> int | None:
    for value in values:
        price = _coerce_price(value)
        if price is not None:
            return price
    return None


def _quote_rows(quotes_json: Any) -> list[dict[str, Any]]:
    if quotes_json is None:
        return []
    if isinstance(quotes_json, dict):
        if isinstance(quotes_json.get("quotes"), list):
            return [row for row in quotes_json["quotes"] if isinstance(row, dict)]
        if isinstance(quotes_json.get("market_sample"), list):
            return [row for row in quotes_json["market_sample"] if isinstance(row, dict)]
        return [quotes_json]
    if isinstance(quotes_json, list):
        return [row for row in quotes_json if isinstance(row, dict)]
    return []


def _labor_time_rows(source_json: Any) -> list[dict[str, Any]]:
    if source_json is None:
        return []
    if isinstance(source_json, dict):
        for key in ("labor_time_sample", "labor_times", "norm_hours_sample", "norm_hours"):
            if isinstance(source_json.get(key), list):
                return [row for row in source_json[key] if isinstance(row, dict)]
        return []
    if isinstance(source_json, list):
        return [row for row in source_json if isinstance(row, dict)]
    return []


def _normalize_quote(row: dict[str, Any]) -> dict[str, Any]:
    row = legacy_work_evidence_row(row)
    source = str(row.get("source") or row.get("source_name") or "").strip()
    city_region = str(row.get("city") or row.get("region") or row.get("city_region") or "").strip()
    operation_name = str(row.get("operation_name") or row.get("operation") or row.get("work_item") or "").strip()
    includes_parts = _parse_bool(row.get("includes_parts"))
    labor_only = _parse_bool(row.get("labor_only"))
    price = _coerce_first_price(row.get("price_rub"), row.get("price"))
    captured_at = str(row.get("captured_at") or datetime.now(UTC).date().isoformat())
    confidence = _normalize_key(str(row.get("confidence") or "medium"))

    reasons: list[str] = []
    if not source:
        reasons.append("missing_source")
    if not operation_name:
        reasons.append("missing_operation_name")
    if price is None:
        reasons.append("missing_or_invalid_price_rub")
    if includes_parts is True:
        reasons.append("includes_parts")
    elif labor_only is False or (includes_parts is None and labor_only is not True):
        reasons.append("labor_only_not_confirmed")

    return {
        **(
            {"evidence_source": row["evidence_source"], "public_source": row.get("public_source")}
            if "evidence_source" in row
            else {}
        ),
        "source": source,
        "city_region": city_region,
        "operation_name": operation_name,
        "normalized_operation": _canonical_operation(operation_name),
        "price_rub": price,
        "includes_parts": includes_parts is True,
        "captured_at": captured_at,
        "confidence": confidence if confidence in {"high", "medium", "low"} else "medium",
        "valid_input": not reasons,
        "reasons": reasons,
    }


def _normalize_quote_sample(rows: list[dict[str, Any]], matcher: OperationMatcher) -> list[dict[str, Any]]:
    adapted = [legacy_work_evidence_row(row) for row in rows]
    identities = [
        {**normalized, "operation_name": matcher.identity(normalized["operation_name"])}
        for normalized in (_normalize_quote(row) for row in adapted)
    ]
    return [_normalize_quote(row) for row in _dedupe_quote_rows(adapted, identities=identities)]


_LABOR_TIME_UNIT_PATTERN = r"(?:нормо[-\s]?)?(?:час(?:а|ы|ов)?|ч|h|hrs?|hours?)\b\.?"


def _has_labor_range_continuation(suffix: str) -> bool:
    suffix = suffix.lstrip()
    unit_match = re.match(rf"(?:-\s*)?{_LABOR_TIME_UNIT_PATTERN}", suffix, re.I)
    if unit_match:
        suffix = suffix[unit_match.end() :].lstrip()
    if re.match(r"до\b", suffix, re.I):
        return True
    if not suffix.startswith(("-", "–", "—")):
        return False
    if not unit_match:
        return True
    remainder = suffix[1:].lstrip()
    return not remainder or bool(re.match(r"(?:[\d+?−-]|nan\b|none\b|null\b|unknown\b|неизвестно\b)", remainder, re.I))


def _coerce_hours(value: Any, *, range_field: bool = False) -> tuple[float | None, list[float] | None]:
    if isinstance(value, bool) or value is None:
        return None, None
    if isinstance(value, (int, float)):
        number = finite_number(value)
        if number is None:
            return None, None
        hours = round(number, 2)
        return (hours, [hours, hours]) if 0 < hours <= 80 else (None, None)
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            return None, None
        low, high = finite_number(value[0]), finite_number(value[1])
        if low is None or high is None:
            return None, None
        start, end = round(low, 2), round(high, 2)
        if 0 < start <= end <= 80:
            return round((start + end) / 2, 2), [start, end]
        return None, None

    text = str(value).replace(",", ".").replace("−", "-")
    number_pattern = _number_text_pattern(text, r"(?<![\d.])(?:[-+]\s*)?\d+(?:\.\d+)?(?![\d.])")
    if number_pattern is None:
        return None, None
    time_unit = _LABOR_TIME_UNIT_PATTERN
    range_match = re.search(
        rf"({number_pattern})\s*(?:{time_unit}\s*)?(?:[-–—]|\bдо\b)\s*({number_pattern})", text, re.I
    )
    if range_match:
        if _has_labor_range_continuation(text[range_match.end() :]):
            return None, None
        low, high = (finite_number(re.sub(r"\s+", "", group)) for group in range_match.groups())
        if low is None or high is None:
            return None, None
        start, end = round(low, 2), round(high, 2)
        if 0 < start <= end <= 80:
            return round((start + end) / 2, 2), [start, end]
        return None, None

    match = re.search(number_pattern, text)
    if not match:
        return None, None
    prefix = text[: match.start()].rstrip()
    suffix = text[match.end() :].lstrip()
    if (
        re.search(r"\b(?:от|до)\s*$", prefix, re.I)
        or (re.search(r"\bот\b", prefix, re.I) and re.search(r"\bдо\b", prefix, re.I))
        or _has_labor_range_continuation(suffix)
    ):
        return None, None
    if prefix.endswith(("–", "—")):
        left = prefix[:-1].strip()
        label = re.search(r"\b(?:норма|время|длительность|продолжительность|hours?)$", left, re.I)
        if (
            (range_field and not label)
            or not left
            or re.search(r"(?:\b(?:nan|none|null|unknown|неизвестно)|\?)$", left, re.I)
        ):
            return None, None
    parsed = finite_number(re.sub(r"\s+", "", match.group(0)))
    if parsed is None:
        return None, None
    hours = round(parsed, 2)
    return (hours, [hours, hours]) if 0 < hours <= 80 else (None, None)


def _coerce_first_hours(*values: Any) -> tuple[float | None, list[float] | None]:
    for value in values:
        hours, hours_range = _coerce_hours(value)
        if hours is not None and hours_range is not None:
            return hours, hours_range
    return None, None


def _normalize_labor_time_row(row: dict[str, Any]) -> dict[str, Any]:
    row = legacy_work_evidence_row(row)
    source = str(row.get("source") or row.get("source_name") or "").strip()
    city_region = str(row.get("city") or row.get("region") or row.get("city_region") or "").strip()
    operation_name = str(row.get("operation_name") or row.get("operation") or row.get("work_item") or "").strip()
    captured_at = str(row.get("captured_at") or datetime.now(UTC).date().isoformat())
    confidence = _normalize_key(str(row.get("confidence") or "low"))
    public_source = _parse_bool(row.get("public_source"))
    official = _parse_bool(row.get("official"))
    if "range_hours" in row:
        hours, hours_range = _coerce_hours(row["range_hours"], range_field=True)
    else:
        hours, hours_range = _coerce_first_hours(
            row.get("hours"), row.get("labor_hours"), row.get("norm_hours"), row.get("time_hours")
        )

    reasons: list[str] = []
    if not source:
        reasons.append("missing_source")
    if not operation_name:
        reasons.append("missing_operation_name")
    if hours is None or hours_range is None:
        reasons.append("missing_or_invalid_labor_time_hours")
    if public_source is not True:
        reasons.append("public_source_not_confirmed")

    return {
        **({"evidence_source": row["evidence_source"]} if "evidence_source" in row else {}),
        "source": source,
        "city_region": city_region,
        "operation_name": operation_name,
        "normalized_operation": _canonical_operation(operation_name),
        "hours": hours,
        "range_hours": hours_range,
        "captured_at": captured_at,
        "confidence": confidence if confidence in {"high", "medium", "low"} else "low",
        "public_source": public_source is True,
        "official": official is True,
        "capture_method": str(row.get("capture_method") or "public_source").strip(),
        "evidence": str(row.get("evidence") or "").strip()[:180],
        "valid_input": not reasons,
        "reasons": reasons,
    }


def _normalize_labor_time_sample(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    result: list[dict[str, Any]] = []
    for row in rows:
        row = legacy_work_evidence_row(row)
        identity = _normalize_labor_time_row(row)
        if identity["valid_input"]:
            key = (
                _source_identity(identity["source"], normalize_whitespace=True),
                _clean_text(identity["operation_name"]),
                identity["hours"],
                tuple(identity["range_hours"]),
                _clean_text(identity["city_region"]),
                _observation_location(row)[1],
                identity["confidence"],
                _parse_bool(row.get("public_source")),
                _parse_bool(row.get("official")),
                identity["capture_method"],
            )
            if key in seen:
                continue
            seen.add(key)
        # Keep every invalid input visible, including different failed values.
        result.append(identity)
    return result


def _round_to_100(value: float | int | None) -> int | None:
    number = finite_number(value)
    if number is None:
        return None
    rounded = finite_number(((number + ROUNDING_STEP_RUB / 2) // ROUNDING_STEP_RUB) * ROUNDING_STEP_RUB)
    return int(rounded) if rounded is not None else None


def _outlier_filter(quotes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if len(quotes) < 5:
        return quotes, []
    prices = [int(quote["price_rub"]) for quote in quotes if quote.get("price_rub") is not None]
    if not prices:
        return [], quotes
    center = median(prices)
    deviations = [abs(price - center) for price in prices]
    mad = median(deviations)
    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for quote in quotes:
        price = int(quote["price_rub"])
        is_outlier = False
        reason = ""
        if mad > 0 and abs(price - center) > 2.5 * mad:
            is_outlier = True
            reason = f"price_outlier_mad_center_{int(center)}"
        elif mad == 0 and (price > center * 3 or price < center / 3):
            is_outlier = True
            reason = f"price_outlier_ratio_center_{int(center)}"
        if is_outlier:
            row = dict(quote)
            row["exclude_reason"] = reason
            excluded.append(row)
        else:
            kept.append(quote)
    return kept, excluded


def _vehicle_class(vehicle_context: dict[str, Any]) -> str:
    text = _clean_text(" ".join(str(value) for value in vehicle_context.values() if value))
    if any(
        token in text
        for token in ("x5", "x6", "gle", "q7", "touareg", "range rover", "premium", "bmw", "mercedes", "audi")
    ):
        return "premium_or_large_suv"
    if any(token in text for token in ("dsg", "s tronic", "0am", "0cw", "02e", "0d9", "0gc")):
        return "vag_dsg"
    if any(token in text for token in ("груз", "truck", "коммерч")):
        return "commercial"
    return "passenger_car"


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        key = _normalize_key(value)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _operation_context_requirements(operation: dict[str, Any], vehicle_context: dict[str, Any]) -> list[str]:
    category = str(operation.get("category") or "general")
    required = list(SAFETY_CONTEXT_BY_CATEGORY.get(category, ["exact_operation", "labor_only_public_quotes"]))
    missing: list[str] = []
    for item in required:
        if item == "vin_or_chassis" and (vehicle_context.get("vin") or vehicle_context.get("chassis")):
            continue
        if item == "transmission_code" and vehicle_context.get("transmission"):
            continue
        if item == "engine" and vehicle_context.get("engine"):
            continue
        if item == "exact_operation" and operation.get("normalized_name"):
            continue
        if item == "labor_only_public_quotes":
            continue
        missing.append(item)
    return missing


def _normalize_operations(work_items: list[str], complaint: str | None) -> tuple[list[dict[str, Any]], bool]:
    complaint_only = False
    items = [item for item in work_items if item.strip()]
    if not items and complaint:
        complaint_only = True
        items = ["диагностика"]
    operations: list[dict[str, Any]] = []
    matcher = OperationMatcher()
    seen: set[str] = set()
    for item in items:
        identity = matcher.identity(item)
        if identity in seen:
            continue
        seen.add(identity)
        normalized_name = _canonical_operation(item)
        category = _operation_category(normalized_name or item)
        safety_flags = []
        if category in SAFETY_CONTEXT_BY_CATEGORY:
            safety_flags.append("safety_critical_verify_vin_or_oem_service_source")
        operations.append(
            {
                "input": item,
                "normalized_name": normalized_name,
                "category": category,
                "labor_only": True,
                "safety_flags": safety_flags,
            }
        )
    return operations, complaint_only


def _operation_estimate(
    *,
    operation: dict[str, Any],
    quotes: list[dict[str, Any]],
    vehicle_context: dict[str, Any],
    matcher: OperationMatcher,
) -> dict[str, Any]:
    operation_name = str(operation.get("input") or operation.get("normalized_name") or "")
    matched: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for quote in quotes:
        if not quote.get("valid_input"):
            row = dict(quote)
            row["exclude_reason"] = ",".join(row.get("reasons", []))
            excluded.append(row)
            continue
        if not matcher.matches(operation_name, str(quote.get("operation_name") or "")):
            continue
        row = dict(quote)
        row["matched_operation"] = operation_name
        matched.append(row)

    regional_rows = {
        region: [quote for quote in matched if _pricing_region(str(quote.get("city_region") or "")) == region]
        for region in ("krasnoyarsk", "saint_petersburg")
    }
    regional_samples: dict[str, dict[str, Any]] = {}
    all_outliers: list[dict[str, Any]] = []
    for region, rows in regional_rows.items():
        valid_rows, outliers = _outlier_filter(rows)
        regional_samples[region] = {
            "valid_quotes": valid_rows,
            "valid_count": len(valid_rows),
            "excluded_outliers": outliers,
        }
        all_outliers.extend(outliers)

    target_region = _pricing_region(str(vehicle_context.get("city") or "")) or "krasnoyarsk"
    alternate_region = "saint_petersburg" if target_region == "krasnoyarsk" else "krasnoyarsk"
    region_preference = (target_region, alternate_region)
    regional_methods = {
        "krasnoyarsk": ("krasnoyarsk_market_mean", KRASNOYARSK_MARKUP),
        "saint_petersburg": ("saint_petersburg_market_mean", SAINT_PETERSBURG_MARKUP),
    }

    selected_region: str | None = None
    selected_method: str | None = None
    selected_multiplier: float | None = None
    for region in region_preference:
        source_count = _source_count(regional_samples[region]["valid_quotes"])
        if (
            regional_samples[region]["valid_count"] >= MIN_CONFIDENT_QUOTES
            and source_count >= MIN_INDEPENDENT_QUOTE_SOURCES
        ):
            selected_region = region
            selected_method, selected_multiplier = regional_methods[region]
            break

    selected_quotes = regional_samples[selected_region]["valid_quotes"] if selected_region else []
    selected_prices = [int(quote["price_rub"]) for quote in selected_quotes if quote.get("price_rub") is not None]
    weak_region = target_region if regional_samples[target_region]["valid_count"] else alternate_region
    weak_prices = [
        int(quote["price_rub"])
        for quote in regional_samples[weak_region]["valid_quotes"]
        if quote.get("price_rub") is not None
    ]
    weak_average = round(sum(weak_prices) / len(weak_prices)) if weak_prices else None
    market_average = round(sum(selected_prices) / len(selected_prices)) if selected_prices else None
    autostop_price = (
        _round_to_100(market_average * selected_multiplier)
        if market_average is not None and selected_multiplier is not None
        else None
    )

    missing_context = _operation_context_requirements(operation, vehicle_context)
    if selected_region is None:
        missing_context.append("regional_market_basis_or_valid_public_labor_hours")
    if not matched:
        missing_context.append("public_krasnoyarsk_or_saint_petersburg_labor_only_price_sample")

    source_count = _source_count(selected_quotes)
    low_quote_confidence = any(quote.get("confidence") == "low" for quote in selected_quotes)
    if not matched:
        confidence = "blocked"
    elif selected_region is None or missing_context:
        confidence = "low"
    elif len(selected_prices) >= 5 and source_count >= 3 and not low_quote_confidence:
        confidence = "high"
    else:
        confidence = "medium"

    unselected_quotes = [quote for quote in matched if quote not in selected_quotes and quote not in all_outliers]

    return {
        "operation": operation_name,
        "category": operation.get("category"),
        "sample": {
            "valid_quotes": selected_quotes,
            "valid_count": len(selected_quotes),
            "raw_matched_count": len(matched),
            "matched_valid_count": len(matched),
            "excluded_outliers": all_outliers,
            "unselected_quotes": unselected_quotes,
            "invalid_quotes": excluded,
            "source_count": source_count,
            "cities": sorted({quote.get("city_region") for quote in selected_quotes if quote.get("city_region")}),
            "regional_counts": {region: sample["valid_count"] for region, sample in regional_samples.items()},
        },
        "weak_average_rub": weak_average,
        "weak_average_region": weak_region if weak_prices else None,
        "market_average_rub": market_average,
        "target_market_region": target_region,
        "regional_preference": list(region_preference),
        "market_region": selected_region,
        "pricing_method": selected_method,
        "price_qualifier": "estimate" if autostop_price is not None else None,
        "pricing_formula": {
            "basis": "arithmetic_mean(selected_city_labor_only_quotes_after_outlier_filter)",
            "multiplier": selected_multiplier,
            "methods_combined": False,
        },
        "russia_average_rub": market_average,
        "autostop_price_rub": autostop_price,
        "confidence": confidence,
        "missing_context": _dedupe(missing_context),
    }


def _rounded_labor_rate(price: int | None, hours: float | None) -> int | None:
    if price is None or not hours:
        return None
    try:
        number = finite_number(price / hours)
    except OverflowError:
        return None
    return round(number) if number is not None else None


def _operation_labor_time_analysis(
    *,
    operation: dict[str, Any],
    labor_time_rows: list[dict[str, Any]],
    russia_average_rub: int | None,
    autostop_price_rub: int | None,
    matcher: OperationMatcher,
) -> dict[str, Any]:
    operation_name = str(operation.get("input") or operation.get("normalized_name") or "")
    matched: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for row in labor_time_rows:
        if not row.get("valid_input"):
            invalid.append(row)
            continue
        if not matcher.matches(operation_name, str(row.get("operation_name") or "")):
            continue
        matched.append(row)

    ranges = [row["range_hours"] for row in matched if row.get("range_hours")]
    hours = [float(row["hours"]) for row in matched if row.get("hours") is not None]
    source_count = _source_count(matched)
    average_hours = round(sum(hours) / len(hours), 2) if hours else None
    range_hours = [min(row[0] for row in ranges), max(row[1] for row in ranges)] if ranges else None

    if not matched:
        confidence = "blocked"
    elif len(matched) >= 2 and source_count >= 2 and not any(row.get("confidence") == "low" for row in matched):
        confidence = "high"
    elif len(matched) >= 1:
        confidence = "low"
    else:
        confidence = "blocked"

    market_rate = _rounded_labor_rate(russia_average_rub, average_hours)
    autostop_rate = _rounded_labor_rate(autostop_price_rub, average_hours)
    if average_hours is None:
        cross_check = "blocked"
    elif autostop_price_rub is not None and autostop_rate is None:
        # Positive-rate overflow still proves the existing upper-bound conflict.
        cross_check = "too_high" if average_hours > 0 and autostop_price_rub > average_hours * 12_000 else "blocked"
    elif autostop_rate is not None and autostop_rate < 500:
        cross_check = "too_low"
    elif autostop_rate is not None and autostop_rate > 12_000:
        cross_check = "too_high"
    else:
        cross_check = "ok"

    return {
        "operation": operation_name,
        "sample": matched,
        "valid_count": len(matched),
        "invalid_count": len(invalid),
        "source_count": source_count,
        "range_hours": range_hours,
        "average_hours": average_hours,
        "confidence": confidence,
        "cross_check": cross_check,
        "effective_market_rate_rub_per_hour": market_rate,
        "autostop_effective_rate_rub_per_hour": autostop_rate,
        "rule": "public labor-time rows are a plausibility layer, not the primary price basis",
    }


def _apply_labor_hour_fallback(
    estimate: dict[str, Any],
    labor_analysis: dict[str, Any],
) -> None:
    if estimate.get("autostop_price_rub") is not None:
        return

    average_hours = labor_analysis.get("average_hours")
    if not isinstance(average_hours, (int, float)) or average_hours <= 0:
        estimate["missing_context"] = _dedupe(
            [
                *estimate.get("missing_context", []),
                "valid_public_labor_hours_for_4000_rub_fallback",
            ]
        )
        return

    estimate["pricing_method"] = "public_labor_hours"
    estimate["market_region"] = None
    estimate["market_average_rub"] = None
    estimate["russia_average_rub"] = None
    estimate["autostop_price_rub"] = _round_to_100(float(average_hours) * AUTOSTOP_LABOR_RATE_RUB_PER_HOUR)
    estimate["pricing_formula"] = {
        "basis": "valid_public_labor_hours_x_hourly_rate",
        "average_hours": float(average_hours),
        "hourly_rate_rub": AUTOSTOP_LABOR_RATE_RUB_PER_HOUR,
        "methods_combined": False,
    }
    estimate["missing_context"] = [
        item
        for item in estimate.get("missing_context", [])
        if item
        not in {
            "regional_market_basis_or_valid_public_labor_hours",
            "public_krasnoyarsk_or_saint_petersburg_labor_only_price_sample",
        }
    ]
    strong_hours = (
        labor_analysis.get("confidence") == "high"
        and int(labor_analysis.get("valid_count") or 0) >= 2
        and int(labor_analysis.get("source_count") or 0) >= 2
    )
    estimate["confidence"] = "medium" if strong_hours and not estimate["missing_context"] else "low"
    estimate["price_qualifier"] = "estimate" if estimate["confidence"] == "medium" else "about"
    labor_analysis["autostop_effective_rate_rub_per_hour"] = AUTOSTOP_LABOR_RATE_RUB_PER_HOUR
    labor_analysis["cross_check"] = "selected_hourly_rate_basis"
    labor_analysis["rule"] = "selected as the exclusive fallback because no regional quote basis qualified"


def _attach_internal_experience(
    *,
    estimate: dict[str, Any],
    operation: dict[str, Any],
    experience_snapshot: dict[str, Any] | None,
) -> None:
    operation_name = str(operation.get("normalized_name") or operation.get("input") or "")
    matches = _find_labor_experience(operation_name, experience_snapshot, limit=3)
    exact = matches[0] if matches and float(matches[0].get("match_score") or 0) >= 0.8 else None
    estimate["internal_experience"] = {
        "available": exact is not None,
        "matches": matches,
        "selected": exact,
        "rule": "historical closed-order prices are an internal anchor, not a final quote",
    }

    public_price = estimate.get("autostop_price_rub")
    internal_price = exact.get("recommended_anchor_rub") if exact else None
    internal_count = int(exact.get("sample_count") or 0) if exact else 0
    recommended: int | None
    recommended_range: list[int | None] | None
    basis: str
    source_families: list[str] = []
    hourly_fallback = estimate.get("pricing_method") == "public_labor_hours"
    if public_price is not None and not hourly_fallback:
        source_families.append("public_regional_sto_market")
    if internal_price is not None and not hourly_fallback:
        source_families.append("internal_closed_repair_order_experience")

    if hourly_fallback:
        recommended = public_price
        recommended_range = [public_price, public_price] if public_price is not None else None
        basis = "public_labor_hours_exclusive"
    elif public_price is not None and internal_price is not None:
        assert exact is not None
        public_weight = max(1, min(5, int(estimate.get("sample", {}).get("valid_count") or 1)))
        internal_weight = max(1, min(10, internal_count))
        recommended = _round_to_100(
            (float(public_price) * public_weight + float(internal_price) * internal_weight)
            / (public_weight + internal_weight)
        )
        range_values = [
            float(value) for value in (exact.get("p25_rub"), exact.get("p75_rub"), public_price) if value is not None
        ]
        recommended_range = [
            _round_to_100(min(range_values)),
            _round_to_100(max(range_values)),
        ]
        basis = "weighted_public_market_and_internal_experience"
    elif internal_price is not None and internal_count >= 3:
        assert exact is not None
        recommended = _round_to_100(float(internal_price))
        recommended_range = [
            _round_to_100(float(exact.get("p25_rub") or internal_price)),
            _round_to_100(float(exact.get("p75_rub") or internal_price)),
        ]
        basis = "internal_experience_provisional"
    else:
        recommended = public_price
        recommended_range = [public_price, public_price] if public_price is not None else None
        basis = "public_market_only" if public_price is not None else "insufficient_evidence"

    estimate["recommended_price_rub"] = recommended
    estimate["recommended_range_rub"] = recommended_range
    estimate["recommendation_basis"] = basis
    estimate["evidence_source_families"] = source_families
    estimate["internal_experience"]["applied_to_price"] = basis in {
        "weighted_public_market_and_internal_experience",
        "internal_experience_provisional",
    }


def _finalize_evidence_confidence(
    estimate: dict[str, Any],
    labor_analysis: dict[str, Any],
) -> None:
    source_families = list(estimate.get("evidence_source_families") or [])
    if labor_analysis.get("valid_count"):
        source_families.append("vehicle_or_operation_labor_time")
    source_families = list(dict.fromkeys(source_families))
    estimate["evidence_source_families"] = source_families
    family_count = len(source_families)
    recommendation = estimate.get("recommended_price_rub")
    if recommendation is None:
        confidence = "blocked"
    elif (
        family_count >= 3
        and not estimate.get("missing_context")
        and labor_analysis.get("cross_check") not in {"too_high", "too_low"}
    ):
        confidence = "high"
    elif family_count >= 2:
        confidence = "medium"
    else:
        confidence = "low"
    estimate["decision_confidence"] = confidence
    estimate["evidence_bundle"] = {
        "source_family_count": family_count,
        "source_families": source_families,
        "high_confidence_requirement": "three independent source families plus exact vehicle/work context",
        "conflict_rule": "show a range and lower confidence when internal, market and labor-time evidence disagree",
    }


def _detect_overlap_adjustments(normalized_operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    adjustments: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for operation in normalized_operations:
        name = str(operation.get("normalized_name") or operation.get("input") or "")
        operation_key = _normalize_key(name)
        if operation_key in seen:
            adjustments.append(
                {
                    "type": "duplicate_operation",
                    "operations": [seen[operation_key], name],
                    "action": "do_not_price_twice",
                }
            )
        else:
            seen[operation_key] = name

    names = [
        str(operation.get("normalized_name") or operation.get("input") or "") for operation in normalized_operations
    ]
    for left in names:
        left_text = _clean_text(left)
        for right in names:
            if left == right:
                continue
            right_text = _clean_text(right)
            if "опорн" in left_text and any(token in right_text for token in ("стойк", "амортиз")):
                adjustments.append(
                    {
                        "type": "possible_included_remove_install",
                        "operations": [left, right],
                        "action": "verify_strut_remove_install_is_not_counted_twice",
                    }
                )
            if (
                "пыльник" in left_text
                and "шрус" in left_text
                and any(token in right_text for token in ("привод", "шрус"))
            ):
                adjustments.append(
                    {
                        "type": "possible_included_driveshaft_operation",
                        "operations": [left, right],
                        "action": "verify_cv_joint_or_driveshaft_remove_install_is_not_counted_twice",
                    }
                )
    unique: list[dict[str, Any]] = []
    seen_adjustments: set[tuple[str, tuple[str, ...]]] = set()
    for adjustment in adjustments:
        key = (str(adjustment.get("type")), tuple(sorted(str(item) for item in adjustment.get("operations", []))))
        if key in seen_adjustments:
            continue
        seen_adjustments.add(key)
        unique.append(adjustment)
    return unique


def _diagnostic_checklist(complaint: str | None, vehicle_context: dict[str, Any]) -> list[str]:
    text = _clean_text(complaint)
    checklist = [
        "Подтвердить жалобу на тест-драйве или при приемке.",
        "Считать ошибки и сохранить короткий список DTC/симптомов.",
        "Разделить диагностику, запчасти и финальный ремонт в смете.",
    ]
    if any(token in text for token in ("пина", "толч", "рыв", "dsg", "акпп", "кпп", "короб")):
        checklist.extend(
            [
                "Проверить коробку: код КПП, уровень/состояние масла, адаптации, ошибки TCM.",
                "Не оценивать мехатроник/ремонт КПП до результата диагностики.",
            ]
        )
    if not (vehicle_context.get("vin") or vehicle_context.get("chassis")):
        checklist.append("Запросить VIN или номер кузова перед точной технической сметой.")
    return checklist


def _pricing_totals(
    operation_estimates: list[dict[str, Any]],
    normalized_operations: list[dict[str, Any]],
    quote_sample: list[dict[str, Any]],
    labor_time_analysis: list[dict[str, Any]],
    *,
    complaint_only: bool,
) -> dict[str, Any]:
    confident_prices = [
        estimate["autostop_price_rub"]
        for estimate in operation_estimates
        if estimate.get("autostop_price_rub") is not None and estimate.get("confidence") in {"high", "medium"}
    ]
    all_operations_priced = bool(operation_estimates) and len(confident_prices) == len(operation_estimates)
    total_works_rub = int(sum(confident_prices)) if all_operations_priced else None
    market_average_values = [
        estimate["market_average_rub"]
        for estimate in operation_estimates
        if estimate.get("market_average_rub") is not None
    ]
    market_average_rub = (
        int(sum(market_average_values))
        if all_operations_priced and len(market_average_values) == len(operation_estimates)
        else None
    )

    operation_confidences = [str(estimate.get("confidence")) for estimate in operation_estimates]
    if not normalized_operations:
        confidence = "blocked"
    elif all(conf == "high" for conf in operation_confidences):
        confidence = "high"
    elif all_operations_priced and all(conf in {"high", "medium"} for conf in operation_confidences):
        confidence = "medium"
    elif any(conf == "blocked" for conf in operation_confidences) and not quote_sample:
        confidence = "blocked"
    else:
        confidence = "low"
    if complaint_only:
        return {
            "all_operations_priced": all_operations_priced,
            "market_average_rub": None,
            "russia_average_rub": None,
            "autostop_price_rub": None,
            "total_works_rub": None,
            "confidence": "low",
        }
    if confidence == "high" and not any(item.get("confidence") in {"high", "medium"} for item in labor_time_analysis):
        confidence = "medium"
    return {
        "all_operations_priced": all_operations_priced,
        "market_average_rub": market_average_rub,
        "russia_average_rub": market_average_rub,
        "autostop_price_rub": total_works_rub,
        "total_works_rub": total_works_rub,
        "confidence": confidence,
    }


def _labor_time_summary(
    normalized_operations: list[dict[str, Any]],
    labor_time_sample: list[dict[str, Any]],
    labor_time_analysis: list[dict[str, Any]],
) -> dict[str, Any]:
    valid_rows = [row for row in labor_time_sample if row.get("valid_input")]
    operation_averages = [
        item["average_hours"] for item in labor_time_analysis if item.get("average_hours") is not None
    ]
    range_hours = None
    if operation_averages:
        ranges = [item["range_hours"] for item in labor_time_analysis if item.get("range_hours")]
        if ranges:
            range_hours = [
                round(sum(item[0] for item in ranges), 2),
                round(sum(item[1] for item in ranges), 2),
            ]

    if not normalized_operations:
        confidence = "blocked"
    elif len(operation_averages) == len(normalized_operations) and all(
        item.get("confidence") in {"high", "medium"} for item in labor_time_analysis
    ):
        confidence = "medium"
    elif valid_rows:
        confidence = "low"
    else:
        confidence = "blocked"

    cross_checks = {str(item.get("cross_check")) for item in labor_time_analysis if item.get("cross_check")}
    if cross_checks.intersection({"too_high", "too_low"}):
        cross_check = "needs_review"
    elif cross_checks == {"ok"}:
        cross_check = "ok"
    elif valid_rows:
        cross_check = "partial"
    else:
        cross_check = "blocked"
    return {
        "valid_rows": valid_rows,
        "operation_averages": operation_averages,
        "average_hours": round(sum(operation_averages), 2) if operation_averages else None,
        "range_hours": range_hours,
        "confidence": confidence,
        "cross_check": cross_check,
    }


def _pricing_next_actions(
    *,
    complaint_only: bool,
    complaint: str | None,
    vehicle_context: dict[str, Any],
    operation_estimates: list[dict[str, Any]],
    normalized_operations: list[dict[str, Any]],
    labor_time_confidence: str,
    overlap_adjustments: list[dict[str, Any]],
) -> list[str]:
    next_actions: list[str] = []
    if complaint_only:
        next_actions.append("Оценить только диагностику; финальный ремонт считать после результата диагностики.")
        next_actions.extend(_diagnostic_checklist(complaint, vehicle_context))
    if any(estimate.get("autostop_price_rub") is None for estimate in operation_estimates):
        target_region = _pricing_region(str(vehicle_context.get("city") or "")) or "krasnoyarsk"
        alternate_region = "saint_petersburg" if target_region == "krasnoyarsk" else "krasnoyarsk"
        region_labels = {"krasnoyarsk": "Красноярска", "saint_petersburg": "Санкт-Петербурга"}
        next_actions.append(
            f"Собрать минимум 3 сопоставимые labor-only цены {region_labels[target_region]}; "
            f"при их отсутствии — {region_labels[alternate_region]}."
        )
    if any(
        estimate.get("pricing_method") == "public_labor_hours" and estimate.get("confidence") == "low"
        for estimate in operation_estimates
    ):
        next_actions.append("Подтвердить публичную трудоёмкость вторым независимым источником перед финальной ценой.")
    if labor_time_confidence == "blocked" and normalized_operations:
        next_actions.append(
            "Автоматически найти публичные нормо-часы/трудоемкость не удалось; использовать цену как рыночную оценку без второго слоя."
        )
    if overlap_adjustments:
        next_actions.append("Проверить пересечения работ при оформлении ЗН, чтобы не считать одну операцию дважды.")
    if any(operation.get("safety_flags") for operation in normalized_operations):
        next_actions.append(
            "Для safety-critical работ сверить состав операции по VIN/OEM или профессиональному service-source."
        )
    if not next_actions:
        next_actions.append(
            "Перед записью в ЗН проверить, что цена без запчастей и операция совпадает с фактической работой."
        )
    return next_actions


def _ready_price_context_matches(field: str, observed: Any, expected: Any) -> bool:
    if observed in (None, ""):
        return True
    if field != "year":
        return bool(observed == expected)
    return (
        isinstance(observed, (int, str))
        and not isinstance(observed, bool)
        and isinstance(expected, (int, str))
        and not isinstance(expected, bool)
        and str(observed).strip() == str(expected).strip()
    )


def _ready_price_evidence(
    price_evidence: dict[str, Any] | None, raw_work_items: list[str], context: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    supplied_evidence: dict[str, Any] | None = None
    if price_evidence is not None:
        if not isinstance(price_evidence, dict):
            return None, "invalid_ready_price_evidence"
        supplied_evidence = price_evidence["data"] if isinstance(price_evidence.get("data"), dict) else price_evidence
        if any(
            row.get("ok") is False or row.get("outcome") not in (None, "success", "partial") or row.get("conflicts")
            for row in (price_evidence, supplied_evidence)
        ):
            return None, "invalid_ready_price_evidence"
        if supplied_evidence.get("work_items") != raw_work_items or not isinstance(
            supplied_evidence.get("observations"), list
        ):
            return None, "invalid_ready_price_evidence"
        if (
            len(supplied_evidence["observations"]) > MAX_QUOTE_ROWS
            or any(not isinstance(row, dict) for row in supplied_evidence["observations"])
            or not isinstance(supplied_evidence.get("vehicle_context", {}), dict)
            or not isinstance(supplied_evidence.get("labor", []), list)
            or len(supplied_evidence.get("labor", [])) > MAX_LABOR_TIME_ROWS
            or any(not isinstance(row, dict) for row in supplied_evidence.get("labor", []))
        ):
            return None, "invalid_ready_price_evidence"
        if any(
            not _ready_price_context_matches(field, supplied_evidence.get("vehicle_context", {}).get(field), value)
            for field, value in context.items()
            if value not in (None, "")
        ):
            return None, "ready_price_context_mismatch"
    return supplied_evidence, None


def _select_labor_experience(
    internal_experience_json: Any,
    supplied_evidence: dict[str, Any] | None,
    use_internal_experience: bool,
) -> tuple[dict[str, Any] | None, bool]:
    """Select the legacy source and track whether ready aggregate errors apply."""
    if isinstance(internal_experience_json, dict):
        return internal_experience_json, False
    if supplied_evidence is not None and isinstance(supplied_evidence.get("provided_aggregate"), dict):
        return supplied_evidence["provided_aggregate"], True
    if use_internal_experience and supplied_evidence is None:
        return _load_labor_experience(), False
    return None, False


def estimate_repair_work_cost(
    *,
    vehicle: str | None = None,
    vin: str | None = None,
    chassis: str | None = None,
    make: str | None = None,
    model: str | None = None,
    year: int | str | None = None,
    engine: str | None = None,
    transmission: str | None = None,
    work_items: str | list[str] | tuple[str, ...] | None = None,
    complaint: str | None = None,
    city: str = "Красноярск",
    quotes_json: Any = None,
    auto_research: bool = True,
    labor_time_policy: str = "public_only",
    internal_experience_json: Any = None,
    use_internal_experience: bool = True,
    price_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a read-only multi-source labor-price estimate."""

    raw_work_items = _as_text_list(work_items)
    supplied_evidence, reuse_error = _ready_price_evidence(
        price_evidence,
        raw_work_items,
        {"make": make, "model": model, "year": year, "engine": engine, "transmission": transmission},
    )
    if reuse_error:
        return {"ok": False, "error": reuse_error, "execution": {"network_calls": 0}}
    input_errors: list[str] = []
    if len(raw_work_items) > MAX_WORK_ITEMS:
        input_errors.append(f"work_items exceeds maximum of {MAX_WORK_ITEMS}")
    if any(len(item) > MAX_WORK_ITEM_CHARS for item in raw_work_items):
        input_errors.append(f"each work item must be at most {MAX_WORK_ITEM_CHARS} characters")
    manual_quote_rows = _quote_rows(quotes_json)
    embedded_labor_time_rows = _labor_time_rows(quotes_json)
    if len(manual_quote_rows) > MAX_QUOTE_ROWS:
        input_errors.append(f"quotes exceeds maximum of {MAX_QUOTE_ROWS}")
    if len(embedded_labor_time_rows) > MAX_LABOR_TIME_ROWS:
        input_errors.append(f"labor_time_sample exceeds maximum of {MAX_LABOR_TIME_ROWS}")
    if input_errors:
        return {
            "ok": False,
            "error": "invalid_input",
            "errors": input_errors,
            "limits": {
                "work_items": MAX_WORK_ITEMS,
                "work_item_chars": MAX_WORK_ITEM_CHARS,
                "quotes": MAX_QUOTE_ROWS,
                "labor_time_rows": MAX_LABOR_TIME_ROWS,
            },
            "read_only": True,
            "crm_write_allowed": False,
        }

    vehicle_context = {
        "vehicle": vehicle,
        "vin": vin,
        "chassis": chassis,
        "make": make,
        "model": model,
        "year": year,
        "engine": engine,
        "transmission": transmission,
        "vehicle_class": None,
        "city": city,
    }
    vehicle_context["vehicle_class"] = _vehicle_class(vehicle_context)

    normalized_operations, complaint_only = _normalize_operations(raw_work_items, complaint)
    identifiers = _identifier_variants(vin, chassis)
    experience_snapshot, ready_aggregate_used = _select_labor_experience(
        internal_experience_json, supplied_evidence, use_internal_experience
    )
    research = (
        {
            "quotes": supplied_evidence["observations"],
            "labor_time_sample": supplied_evidence.get("labor", []),
            "sources_checked": [],
            "warnings": [],
            "enabled": False,
            "access_mode": "provided_evidence",
        }
        if supplied_evidence is not None
        else collect_public_work_pricing_research(
            vehicle_context=_research_vehicle_context(vehicle_context),
            operations=_replace_identifiers(normalized_operations, identifiers, "", normalize_whitespace=False),
            city=_replace_identifiers(city, identifiers, "", normalize_whitespace=False),
            auto_research=bool(auto_research and not manual_quote_rows),
            labor_time_policy=labor_time_policy,
        )
    )
    matcher = OperationMatcher(vehicle_context)
    quote_sample = _normalize_quote_sample([*manual_quote_rows, *research.get("quotes", [])], matcher)
    labor_time_sample = _normalize_labor_time_sample(
        [*embedded_labor_time_rows, *research.get("labor_time_sample", [])]
    )

    missing_context: list[str] = []
    if not any((vehicle, make, model, vin, chassis)):
        missing_context.append("vehicle_identity")
    if not normalized_operations:
        missing_context.append("exact_work_items")

    operation_estimates = [
        _operation_estimate(operation=operation, quotes=quote_sample, vehicle_context=vehicle_context, matcher=matcher)
        for operation in normalized_operations
    ]
    labor_time_analysis = [
        _operation_labor_time_analysis(
            operation=operation,
            labor_time_rows=labor_time_sample,
            russia_average_rub=estimate.get("russia_average_rub"),
            autostop_price_rub=estimate.get("autostop_price_rub"),
            matcher=matcher,
        )
        for operation, estimate in zip(normalized_operations, operation_estimates, strict=False)
    ]
    for operation, estimate, labor_analysis in zip(
        normalized_operations,
        operation_estimates,
        labor_time_analysis,
        strict=False,
    ):
        _apply_labor_hour_fallback(estimate, labor_analysis)
        estimate["labor_time_analysis"] = labor_analysis
        try:
            _attach_internal_experience(
                estimate=estimate,
                operation=operation,
                experience_snapshot=experience_snapshot,
            )
        except (TypeError, ValueError, OverflowError):
            if not ready_aggregate_used:
                raise
            return {"ok": False, "error": "invalid_ready_price_evidence", "execution": {"network_calls": 0}}
        _finalize_evidence_confidence(estimate, labor_analysis)

    for operation in operation_estimates:
        missing_context.extend(operation.get("missing_context", []))
    if normalized_operations and not any(item.get("valid_count") for item in labor_time_analysis):
        missing_context.append("public_labor_time_or_norm_hours_sample")
    if complaint_only:
        missing_context.extend(["confirmed_repair_work_items", "diagnostic_result_before_final_repair_estimate"])

    totals = _pricing_totals(
        operation_estimates,
        normalized_operations,
        quote_sample,
        labor_time_analysis,
        complaint_only=complaint_only,
    )

    valid_quotes = [
        quote for estimate in operation_estimates for quote in estimate.get("sample", {}).get("valid_quotes", [])
    ]
    excluded_outliers = [
        quote for estimate in operation_estimates for quote in estimate.get("sample", {}).get("excluded_outliers", [])
    ]
    invalid_quotes = [quote for quote in quote_sample if not quote.get("valid_input")]
    labor_summary = _labor_time_summary(normalized_operations, labor_time_sample, labor_time_analysis)
    overlap_adjustments = _detect_overlap_adjustments(normalized_operations)
    next_actions = _pricing_next_actions(
        complaint_only=complaint_only,
        complaint=complaint,
        vehicle_context=vehicle_context,
        operation_estimates=operation_estimates,
        normalized_operations=normalized_operations,
        labor_time_confidence=str(labor_summary["confidence"]),
        overlap_adjustments=overlap_adjustments,
    )

    manager_lines = [
        {
            "operation": estimate.get("operation"),
            "pricing_method": estimate.get("pricing_method"),
            "price_qualifier": estimate.get("price_qualifier"),
            "target_market_region": estimate.get("target_market_region"),
            "market_region": estimate.get("market_region"),
            "market_average_rub": estimate.get("market_average_rub"),
            "russia_average_rub": estimate.get("russia_average_rub"),
            "autostop_price_rub": estimate.get("autostop_price_rub"),
            "recommended_price_rub": estimate.get("recommended_price_rub"),
            "recommended_range_rub": estimate.get("recommended_range_rub"),
            "confidence": estimate.get("confidence"),
            "decision_confidence": estimate.get("decision_confidence"),
            "norm_hours": estimate.get("labor_time_analysis", {}).get("average_hours"),
            "source_families": estimate.get("evidence_source_families"),
        }
        for estimate in operation_estimates
    ]
    recommended_values = [
        int(estimate["recommended_price_rub"])
        for estimate in operation_estimates
        if estimate.get("recommended_price_rub") is not None
    ]
    recommended_total = (
        sum(recommended_values)
        if operation_estimates and len(recommended_values) == len(operation_estimates) and not complaint_only
        else None
    )
    decision_confidences = [str(estimate.get("decision_confidence")) for estimate in operation_estimates]
    if not decision_confidences or all(value == "blocked" for value in decision_confidences):
        decision_confidence = "blocked"
    elif all(value == "high" for value in decision_confidences):
        decision_confidence = "high"
    elif recommended_total is not None and all(value in {"high", "medium"} for value in decision_confidences):
        decision_confidence = "medium"
    else:
        decision_confidence = "low"

    target_market_region = (
        str(operation_estimates[0].get("target_market_region"))
        if operation_estimates
        else (_pricing_region(city) or "krasnoyarsk")
    )
    alternate_market_region = "saint_petersburg" if target_market_region == "krasnoyarsk" else "krasnoyarsk"
    regional_preference = (
        list(operation_estimates[0].get("regional_preference") or [])
        if operation_estimates
        else [target_market_region, alternate_market_region]
    )

    response = {
        "ok": True,
        "mode": "diagnostic_first" if complaint_only else "work_estimate",
        "read_only": True,
        "crm_write_allowed": False,
        "vehicle_context": _public_vehicle_context(vehicle_context),
        "normalized_operations": normalized_operations,
        "operation_estimates": operation_estimates,
        "labor_time_sample": {
            "rows": labor_summary["valid_rows"],
            "valid_count": len(labor_summary["valid_rows"]),
            "invalid_count": len([row for row in labor_time_sample if not row.get("valid_input")]),
            "sample_rules": [
                "public labor-time mentions only",
                "do not present public rows as official OEM norm-hours",
                "use as an exclusive 4000-rub/hour fallback only when no regional quote basis qualifies",
            ],
        },
        "labor_time_analysis": labor_time_analysis,
        "labor_time_range_hours": labor_summary["range_hours"],
        "labor_time_average_hours": labor_summary["average_hours"],
        "labor_time_confidence": labor_summary["confidence"],
        "labor_time_cross_check": labor_summary["cross_check"],
        "overlap_adjustments": overlap_adjustments,
        "sources_checked": research.get("sources_checked", []),
        "pricing_basis": {
            "model": "exclusive_target_region_market_or_labor_hour_v2",
            "target_market_region": target_market_region,
            "regional_preference": regional_preference,
            "regional_methods": {
                "krasnoyarsk": "labor_only_mean_x_1_45",
                "saint_petersburg": "labor_only_mean_x_1_15",
            },
            "fallback": "valid_public_labor_hours_x_4000_rub",
            "selection_rule": "target_city_region_then_alternate_supported_region_then_public_labor_hours",
            "methods_combined": False,
            "internal": "aggregate_only_closed_repair_order_experience",
            "market": "city_specific_public_sto_labor_only_prices",
            "labor_time": "valid_public_vehicle_or_operation_labor_hours",
            "vehicle_context": "live_crm_or_verified_vehicle_identity",
            "labor_time_policy": labor_time_policy,
            "auto_research": bool(auto_research),
            "internal_experience_enabled": bool(use_internal_experience),
            "internal_experience_available": experience_snapshot is not None,
            "internal_experience_schema_version": (
                experience_snapshot.get("schema_version") if experience_snapshot else None
            ),
            "manual_owner_labor_time_required": False,
            "rule": "Select exactly one public pricing method per operation; incomplete evidence cannot create a confident final price.",
        },
        "market_sample": {
            "quotes": valid_quotes,
            "valid_count": len(valid_quotes),
            "invalid_count": len(invalid_quotes),
            "excluded_outliers": excluded_outliers,
            "source_count": _source_count(valid_quotes),
            "cities": sorted({quote.get("city_region") for quote in valid_quotes if quote.get("city_region")}),
            "sample_rules": [
                "labor-only prices only",
                "do not mix cities in one arithmetic mean",
                "prefer 3+ target-city quotes, otherwise 3+ alternate supported-region quotes",
                "comparable operation and vehicle class",
                "exclude outliers before arithmetic mean",
            ],
        },
        "market_average_rub": totals["market_average_rub"],
        "russia_average_rub": totals["russia_average_rub"],
        "autostop_price_rub": totals["autostop_price_rub"],
        "total_works_rub": totals["total_works_rub"],
        "confidence": totals["confidence"],
        "recommended_total_works_rub": recommended_total,
        "decision_confidence": decision_confidence,
        "missing_context": _dedupe(missing_context),
        "next_actions": _dedupe(next_actions),
        "manager_summary": {
            "lines": manager_lines,
            "card_text_rule": (
                "В разделе расчёта работ кратко укажи работу, AutoStop цену, уверенность и что проверить. "
                "Момент оформления и полный состав клиентской карточки определяет "
                ".agents/skills/manage-autostop-client/SKILL.md из выбранного комплекта инструкций, не из cwd."
            ),
        },
        "formula": {
            "selection": "target_city_region_then_alternate_supported_region_then_public_labor_hours",
            "target_market_region": target_market_region,
            "regional_preference": regional_preference,
            "methods_combined": False,
            "krasnoyarsk_market": {
                "basis": "arithmetic_mean(3+_comparable_labor_only_quotes_after_outlier_filter)",
                "markup_multiplier": KRASNOYARSK_MARKUP,
            },
            "saint_petersburg_market": {
                "basis": "arithmetic_mean(3+_comparable_labor_only_quotes_after_outlier_filter)",
                "markup_multiplier": SAINT_PETERSBURG_MARKUP,
            },
            "public_labor_hours": {
                "basis": "valid_public_labor_hours",
                "hourly_rate_rub": AUTOSTOP_LABOR_RATE_RUB_PER_HOUR,
            },
            "rounding": "round_to_nearest_100_rub",
            "minimum_confident_quotes": MIN_CONFIDENT_QUOTES,
            "compatibility_aliases": {"russia_average_rub": "market_average_rub"},
        },
        "warnings": [
            "Do not call replace_repair_order_works from this estimate.",
            "Parts, fluids, materials, and procurement markup are separate from labor pricing.",
            "Public labor-time rows are not official OEM norm-hours and are used only as the exclusive hourly fallback.",
            "Internal repair-order aggregates are historical anchors; verify current scope and market before a customer quote.",
        ],
        "privacy": {
            "raw_vehicle_identifier_redacted_from_output": bool(
                vehicle_context.get("vin") or vehicle_context.get("chassis")
            ),
            "raw_vehicle_identifier_removed_from_public_research_queries": bool(
                vehicle_context.get("vin") or vehicle_context.get("chassis")
            ),
        },
        "research": {
            "enabled": research.get("enabled", False),
            "policy": research.get("policy"),
            "access_mode": research.get("access_mode"),
            "search_queries": research.get("search_queries", {}),
            "warnings": research.get("warnings", []),
        },
        "playbook": ".agents/skills/manage-autostop-store/SKILL.md",
        "source_catalog": "docs/agent/automotive_sources/automotive_repair_sources_catalog.json",
        "instruction_reference_rule": (
            "Пути playbook, source_catalog и клиентского скилла относятся к выбранному корню инструкций: "
            "для рабочего Telegram — к закреплённым за заданием root/revision; cwd не меняет этот выбор."
        ),
    }
    return _replace_identifiers(response, identifiers, "[REDACTED_IDENTIFIER]", normalize_whitespace=False)
