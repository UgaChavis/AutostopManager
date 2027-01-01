"""Read-only, evidence-gated assessment of public part-market observations."""

from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, date, datetime
from statistics import median
from typing import Any
from urllib.parse import urlsplit, urlunsplit


_MAX_OBSERVATIONS = 60
_MAX_PRICE_RUB = 10_000_000
_MAX_REGION_LENGTH = 100
_MAX_EXCERPT_LENGTH = 1200
_CURRENT_OBSERVATION_MAX_AGE_DAYS = 7
_ARTICLE_TOKEN = re.compile(r"[^\W_][\w._/\\-]*", re.UNICODE)
_EXPLICIT_ARTICLE_LABEL = re.compile(r"(?<!\w)(?:sku|article|артикул)(?!\w)(?:\s*[:=#№]\s*|\s+)", re.IGNORECASE)
_PRICE_IN_RUB = re.compile(
    r"(?<![\w.,:+\-−–—/'’‘\\])(?P<amount>[+\-−]?\s*[.,]?[^\W\d_]*\d[\w]*"
    r"(?:[\s.,:/'’‘\\\-−–—]+\d[\w]*)*[.,]?)\s*(?:₽|руб(?:\.|лей|ля|ль)?|р\.?|rub)(?!\w)",
    re.IGNORECASE,
)
# Match the label next to this amount only. A discount, instalment or delivery
# charge can look like a complete price even when it is the only sum on the page.
_PRICE_PERIOD = r"(?:день|сут(?:ки)?|нед(?:елю)?|мес(?:яц)?|квартал|год|day|week|mo(?:nth)?|year)"
_PRICE_ESTIMATE = r"(?:примерно|приблизительно|прибл\.|около|порядка|ориентир|ориентировочно)"
_SERVICE_CHARGE = r"за\s+(?:доставку|монтаж|установку|работу)"
_PARTIAL_PRICE_LABEL = (
    r"(?:аванс|предоплата|задаток|залог|доплата|(?:(?:первый|первоначальный)\s+)?взнос"
    r"|(?:первый\s+)?плат[её]ж|рассрочка|скидка|экономия|выгода|бонус|к[еэ]шб[еэ]к"
    r"|доставка|монтаж|установка|работа)"
)
_NON_EXACT_PRICE_BEFORE = re.compile(
    r"(?:[<>≤≥≈~]=?|(?<!\w)(?:от|до|начиная\s+с|не\s+(?:менее|более|дороже|дешевле)|менее|более|меньше|больше"
    rf"|from|up\s+to|{_PRICE_ESTIMATE}|в\s+районе|в\s+{_PRICE_PERIOD}|{_SERVICE_CHARGE}"
    r"|(?:примерная|ориентировочная|приблизительная|предварительная)\s+(?:цена|стоимость)"
    r"|(?:плат[её]ж(?:а|ей|и)|частями|в\s+рассрочку)\s+по"
    r"|(?:сумма|размер)\s+(?:аванса|предоплаты|задатка|залога|доплаты|скидки)"
    r"|(?:цена|стоимость)\s+(?:доставки|монтажа|установки|работы)"
    r"|доставка\s+(?:по\s+городу|курьером|за)|сэкономьте|доплатить(?:\s+ещ[её])?"
    rf"|{_PARTIAL_PRICE_LABEL}(?:\s+(?:в\s+размере|по|на|за\s+комплект))?)\s*[:=–—-]?)\s*[(«\[]?\s*\Z",
    re.IGNORECASE,
)
_NON_EXACT_PRICE_AFTER = re.compile(
    r"\.?\s*(?:"
    rf"(?:(?:(?:в\s+рассрочку|раз)\s+)?(?:/|в\s+|за\s+|per\s+)\s*{_PRICE_PERIOD}"
    r"(?!\s+(?:заказа|покупки|оплаты|распродажи|доставки|получения)\b)"
    r"|ежедневно|еженедельно|ежемесячно|ежеквартально|ежегодно"
    r"|каждый\s+(?:день|месяц|год)|каждые\s+\d+\s+(?:дня|дней|недели|недель|месяца|месяцев)"
    rf"|{_SERVICE_CHARGE}|или\s+дешевле|и\s+выше)(?!\w)"
    r"|(?:/\s*шт\.?\s*)?[)»\](]?\s*\?"
    rf"|(?:[(\[–—-]\s*)?(?:{_PARTIAL_PRICE_LABEL}|скидки|{_PRICE_ESTIMATE}"
    r"|в\s+качестве\s+(?:аванса|задатка|залога|предоплаты))(?=\s*(?:[)\],.;!?]|\Z)))",
    re.IGNORECASE,
)
_WHOLE_RUBLE_AMOUNT = re.compile(r"(?P<whole>\d{1,3}(?: \d{3})+|\d+)(?:[.,](?P<fraction>\d{1,2}))?\Z")
_DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", re.IGNORECASE)
_VIN_LIKE = re.compile(
    r"(?<![A-HJ-NPR-Z0-9])(?:"
    r"[A-HJ-NPR-Z0-9]{17}"
    r"|[A-HJ-NPR-Z0-9]{3}[ ._/\\-][A-HJ-NPR-Z0-9]{14}"
    r"|[A-HJ-NPR-Z0-9]{3}[ ._/\\-][A-HJ-NPR-Z0-9]{6}[ ._/\\-][A-HJ-NPR-Z0-9]{8}"
    r")(?![A-HJ-NPR-Z0-9])",
    re.I,
)
_KIND_ALIASES = {
    "original": "original",
    "оригинал": "original",
    "oem": "original",
    "analog": "analog",
    "аналог": "analog",
    "aftermarket": "analog",
}
_CONDITION_ALIASES = {
    "new": "new",
    "новый": "new",
    "новая": "new",
    "новое": "new",
    "used": "used",
    "б/у": "used",
    "бу": "used",
    "unknown": "unknown",
    "неизвестно": "unknown",
}
_CONDITION_MARKERS = {
    "new": re.compile(
        r"(?<!\w)(?:нов(?:ый|ая|ое|ые)|(?:brand[\s\-‐‑‒–—−]+)?new|unused|"
        r"не\s+использова(?:л(?:ся|ась|ось|ись)|н(?:а|о|ы)?))(?!\w)",
        re.IGNORECASE,
    ),
    "used": re.compile(
        r"(?<!\w)(?:б\s*/\s*у|бу|used|с\s+разборки|контрактн(?:ый|ая|ое|ые))(?!\w)",
        re.IGNORECASE,
    ),
}
_CONDITION_MODIFIER = re.compile(
    r"(?<!\w)(?P<operator>не|ни|нет|not|no|never|как|like|as)"
    r"(?:[\s\-‐‑‒–—−\"'«»()\[\]:]+(?:совсем|очень|полностью|абсолютно|совершенно|"
    r"действительно|really|quite|entirely|totally|как|like|as))*[\s\-‐‑‒–—−\"'«»()\[\]:]+\Z",
    re.IGNORECASE,
)
_OFFER_CLAUSE = re.compile(r"[^;|!?]+")
_PACKAGING_SUBJECT = r"(?:упаковк|коробк)(?:а|и|е|у|ой|ою|ам|ами|ах)|packaging|packages?|box(?:es)?"
_PACKAGING_BEFORE = re.compile(rf"(?<!\w)(?:{_PACKAGING_SUBJECT})(?!\w)[\s:–—-]*\Z", re.IGNORECASE)
_PACKAGING_AFTER = re.compile(rf"\A[\s:–—-]*(?:{_PACKAGING_SUBJECT})(?!\w)", re.IGNORECASE)
_REGION_COUNTRY = r"(?:россия|российская федерация|рф|russia)"
_REGION_COUNTRY_MARKER = re.compile(rf"(?<!\w){_REGION_COUNTRY}(?!\w)")
_REGION_EXCLUSION = re.compile(
    r"(?<!\w)(?:не|ни|нет|без|кроме|исключая|исключением|not|no|never|except|excluding|without)(?!\w)"
)
_REGION_SEPARATOR = r"(?:\s*[,;:/–—-]\s*|\s+)"
_SEGMENT_ORDER = tuple(
    (kind, condition, region_scope)
    for kind in ("original", "analog")
    for condition in ("new", "used", "unknown")
    for region_scope in ("krasnoyarsk", "rf")
)


def _compact(value: Any, *, limit: int) -> str:
    # A shortened prefix or a stringified collection is not evidence.
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else ""


def _normalize_article(value: Any) -> str:
    if type(value) is int and 0 < value < 10**48:
        value = str(value)
    text = _compact(value, limit=80).upper()
    normalized = "".join(character for character in text if character.isalnum())
    return normalized if 3 <= len(normalized) <= 48 else ""


def _normalize_brand(value: Any) -> str:
    normalized = "".join(character for character in _compact(value, limit=80).upper() if character.isalnum())
    return normalized if 2 <= len(normalized) <= 48 else ""


def _contains_article(excerpt: str, article: str) -> bool:
    return any(_normalize_article(token) == article for token in _ARTICLE_TOKEN.findall(excerpt))


def _brand_pattern(raw_brand: Any) -> str:
    tokens = re.findall(r"[^\W_]+", _compact(raw_brand, limit=80), re.UNICODE)
    if not tokens:
        return ""
    return r"(?<![^\W_])" + r"[\s._/\\-]*".join(re.escape(token) for token in tokens) + r"(?![^\W_])"


def _brand_labels_reference(brand: re.Match[str], reference: re.Match[str]) -> bool:
    separators = " :№#=()[]«»–—-"
    if brand.end() <= reference.start():
        gap = brand.string[brand.end() : reference.start()].lstrip(separators)
        return not gap or bool(_EXPLICIT_ARTICLE_LABEL.fullmatch(gap))
    if reference.end() <= brand.start():
        return not brand.string[reference.end() : brand.start()].strip(separators)
    return True


def _contains_brand(excerpt: str, raw_brand: Any, *, reference: str | None = None) -> bool:
    pattern = _brand_pattern(raw_brand)
    if not pattern:
        return False
    # In "Brembo P111 для Ford 1712024", Ford identifies only the reference.
    references = (
        [m for m in _ARTICLE_TOKEN.finditer(excerpt) if _normalize_article(m[0]) == reference] if reference else []
    )
    return any(
        not any(_brand_labels_reference(brand, ref) for ref in references)
        for brand in re.finditer(pattern, excerpt, re.IGNORECASE)
    )


def _integer_ruble_amount(amount: str) -> int | None:
    matched = _WHOLE_RUBLE_AMOUNT.fullmatch(amount.removeprefix("+").strip())
    if matched is None or any(digit != "0" for digit in matched.group("fraction") or ""):
        return None
    return int(matched.group("whole").replace(" ", ""))


def _money_tokens(excerpt: str, *, allowed_articles: set[str]) -> list[tuple[int, int | None]]:
    prices: list[tuple[int, int | None]] = []
    for match in _PRICE_IN_RUB.finditer(excerpt):
        amount = match.group("amount")
        start = match.start("amount")
        start += len(amount) - len(amount.lstrip())
        amount = amount.lstrip()
        price = _integer_ruble_amount(amount)
        # Only an exact known SKU can separate an otherwise invalid numeric run
        # from its price. A valid whole amount always takes precedence: article
        # 123 must not turn the monetary amount "123 500" into 500 rubles.
        if price is None:
            prefix = _ARTICLE_TOKEN.match(amount)
            separator = re.match(r"(?:\s+|:\s*)", amount[prefix.end() :]) if prefix else None
            if prefix and separator and _normalize_article(prefix[0]) in allowed_articles:
                punctuation = not prefix[0].isalnum() or ":" in separator[0]
                previous_article = _contains_article(excerpt[:start], _normalize_article(prefix[0]))
                remainder_start = prefix.end() + separator.end()
                remainder_price = _integer_ruble_amount(amount[remainder_start:])
                if remainder_price is not None and not (punctuation and previous_article):
                    start += remainder_start
                    price = remainder_price
        # Unsupported amounts remain evidence of ambiguity next to a valid
        # price; never silently discard a fractional or negative money token.
        if _NON_EXACT_PRICE_BEFORE.search(excerpt[:start]) or _NON_EXACT_PRICE_AFTER.match(excerpt, match.end()):
            price = None
        prices.append((start, price))
    return prices


def _sku_like_token(token: str) -> bool:
    normalized = _normalize_article(token)
    if not normalized or sum(character.isdigit() for character in normalized) < 3:
        return False
    return not (normalized.isdecimal() and len(normalized) == 4 and 1900 <= int(normalized) <= 2099)


def _price_tied_to_article(
    excerpt: str,
    *,
    article: str,
    target_article: str,
    kind: str,
    price_rub: int,
    money_tokens: list[tuple[int, int | None]],
) -> bool:
    allowed_articles = {article, target_article} if kind == "analog" else {article}
    for price_position, price in money_tokens:
        if price != price_rub:
            continue
        preceding_tokens = [
            (match.start(), match.end(), _normalize_article(match.group()))
            for match in _ARTICLE_TOKEN.finditer(excerpt, 0, price_position)
        ]
        article_spans = [(start, end) for start, end, token in preceding_tokens if token == article]
        if not article_spans:
            continue
        last_article_position, last_article_end = article_spans[-1]
        allowed_spans = [(start, end) for start, end, token in preceding_tokens if token in allowed_articles]
        explicit_articles = [
            _normalize_article(match[0])
            for label in _EXPLICIT_ARTICLE_LABEL.finditer(excerpt, last_article_end, price_position)
            if not any(start <= label.start() < end for start, end in allowed_spans)
            if (match := _ARTICLE_TOKEN.match(excerpt, label.end(), price_position))
        ]
        if any(token and token not in allowed_articles for token in explicit_articles):
            continue
        if not any(
            position > last_article_position and token not in allowed_articles and _sku_like_token(token)
            for position, _end, token in preceding_tokens
        ):
            return True
    return False


def _price(value: Any) -> int | None:
    # A floating-point conversion can erase a nonzero fraction in a quoted amount.
    if isinstance(value, str):
        text = value.strip()
        value = _integer_ruble_amount(text) if len(text) <= _MAX_EXCERPT_LENGTH else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= _MAX_PRICE_RUB:
        return None
    whole = int(value)
    return whole if whole == value else None


def _public_source_url(value: Any) -> tuple[str, str] | None:
    raw = value.strip() if isinstance(value, str) else ""
    if not raw or len(raw) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\]", raw):
        return None
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").casefold().rstrip(".")
    except ValueError:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if (
        parsed.scheme != "https"
        or not host
        or port == 0
        or parsed.netloc.endswith(":")
        or parsed.username is not None
        or parsed.password is not None
        or host in {"localhost", "localhost.localdomain"}
        or host.endswith((".localhost", ".local", ".internal", ".onion"))
        or (address is not None and not address.is_global)
        or (address is None and not _DOMAIN.fullmatch(host))
    ):
        return None
    source_address = (address.ipv4_mapped or address) if isinstance(address, ipaddress.IPv6Address) else address
    source_key = (
        source_address.compressed if source_address is not None else (host[4:] if host.startswith("www.") else host)
    )
    authority = f"[{host}]" if address is not None and address.version == 6 else host
    if port is not None:
        authority = f"{authority}:{port}"
    return urlunsplit(("https", authority, parsed.path or "/", "", "")), source_key


def _date_value(value: Any, *, today: date) -> date | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        return None
    try:
        value_date = date.fromisoformat(raw)
    except ValueError:
        return None
    return value_date if value_date <= today else None


def _observed_freshness(value: Any, *, today: date) -> tuple[str, int, str] | None:
    observed = _date_value(value, today=today)
    if observed is None:
        return None
    age_days = (today - observed).days
    return (
        observed.isoformat(),
        age_days,
        "stale" if age_days > _CURRENT_OBSERVATION_MAX_AGE_DAYS else "recent",
    )


def _publication_freshness(value: Any, *, today: date) -> tuple[str | None, int | None, str] | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None, "publication_date_missing"
    published = _date_value(value, today=today)
    if published is None:
        return None
    age_days = (today - published).days
    return published.isoformat(), age_days, "stale" if age_days > 30 else "fresh"


def _kind(value: Any) -> str:
    return _KIND_ALIASES.get(_compact(value, limit=30).casefold(), "")


def _condition(value: Any) -> str:
    return _CONDITION_ALIASES.get(_compact(value, limit=30).casefold(), "")


def _foreign_article_spans(excerpt: str, articles: set[str], brands: tuple[Any, ...]) -> list[tuple[int, int]]:
    tokens = list(_ARTICLE_TOKEN.finditer(excerpt))
    known_spans = [token.span() for token in tokens if _normalize_article(token[0]) in articles]
    for brand in brands:
        if pattern := _brand_pattern(brand):
            known_spans.extend(match.span() for match in re.finditer(pattern, excerpt, re.IGNORECASE))
    money_spans = [match.span() for match in _PRICE_IN_RUB.finditer(excerpt)]
    foreign = [
        token.span()
        for token in tokens
        if _normalize_article(token[0]) not in articles
        and not any(start <= token.start() and token.end() <= end for start, end in known_spans)
        and _sku_like_token(token[0])
        and not any(start <= token.start() and token.end() <= end for start, end in money_spans)
    ]
    for label in _EXPLICIT_ARTICLE_LABEL.finditer(excerpt):
        if any(start <= label.start() < end for start, end in known_spans):
            continue
        token = _ARTICLE_TOKEN.match(excerpt, label.end())
        if token and (normalized := _normalize_article(token[0])) and normalized not in articles:
            foreign.append(token.span())
    return foreign


def _offer_scope(excerpt: str, *, article: str, articles: set[str], brands: tuple[Any, ...]) -> tuple[str, str]:
    foreign_spans = _foreign_article_spans(excerpt, articles, brands)
    scoped = list(excerpt)
    target_scope = None
    heading_end = 0
    for clause in _OFFER_CLAUSE.finditer(excerpt):
        if any(clause.start() <= start < clause.end() for start, _end in foreign_spans):
            target_scope = False
        elif _contains_article(clause[0], article):
            # A separate heading ("Ford; 1712024") belongs only to the first product.
            if target_scope is None:
                heading_end = clause.start()
            target_scope = True
        elif any(_contains_article(clause[0], reference) for reference in articles):
            target_scope = False
        # A clause without another product inherits the preceding product;
        # a foreign or ambiguous product keeps that scope until the offer's
        # article is stated again. Cross references alone cannot start it.
        if not target_scope:
            scoped[clause.start() : clause.end()] = "\0" * len(clause[0])
    own_text = "".join(scoped)
    return excerpt[:heading_end] + own_text[heading_end:], own_text


def _condition_supported(excerpt: str, condition: str, *, articles: set[str], brands: tuple[Any, ...]) -> bool:
    if condition == "unknown":
        return True
    # Mask known identity spans using a non-whitespace separator, so a SKU or
    # brand cannot prove a state or join a condition phrase across that span.
    spans = [marker.span() for marker in _ARTICLE_TOKEN.finditer(excerpt) if _normalize_article(marker[0]) in articles]
    for raw_brand in brands:
        brand_pattern = _brand_pattern(raw_brand)
        if brand_pattern:
            spans.extend(marker.span() for marker in re.finditer(brand_pattern, excerpt, re.IGNORECASE))
    condition_text = list(excerpt)
    for start, end in spans:
        condition_text[start:end] = "\0" * (end - start)
    evidence_text = "".join(condition_text)
    affirmed: set[str] = set()
    denied: set[str] = set()
    for candidate, pattern in _CONDITION_MARKERS.items():
        for marker in pattern.finditer(evidence_text):
            if _PACKAGING_BEFORE.search(excerpt[: marker.start()]) or _PACKAGING_AFTER.match(excerpt[marker.end() :]):
                continue
            modifier = _CONDITION_MODIFIER.search(excerpt[: marker.start()])
            operator = modifier["operator"].casefold() if modifier is not None else ""
            if not operator or (candidate == "used" and operator in {"как", "as"}):
                affirmed.add(candidate)
            elif operator not in {"как", "like", "as"}:
                denied.add(candidate)
    # A negated or conflicting claim must never enter a known-condition median.
    # Explicit non-use phrases are complete new markers, not negated used ones.
    return affirmed == {condition} and condition not in denied


def _region_scope(value: Any, target_region: str) -> str:
    region = _compact(value, limit=_MAX_REGION_LENGTH).casefold()
    if not region or len(region) > _MAX_REGION_LENGTH or _REGION_EXCLUSION.search(region):
        return ""

    target = _compact(target_region, limit=_MAX_REGION_LENGTH).casefold()
    city = rf"(?:г\.\s*|город\s+)?{re.escape(target)}"
    country = _REGION_COUNTRY
    local_label = region
    if (region[0], region[-1]) in {("(", ")"), ("[", "]")}:
        local_label = region[1:-1].strip()
    local_layouts = (
        city,
        rf"{city}{_REGION_SEPARATOR}{country}",
        rf"{country}{_REGION_SEPARATOR}{city}",
        rf"{city}\s*\(\s*{country}\s*\)",
        rf"{city}\s*\[\s*{country}\s*\]",
        rf"{country}\s*\(\s*{city}\s*\)",
        rf"{country}\s*\[\s*{city}\s*\]",
    )
    if target and any(re.fullmatch(layout, local_label) for layout in local_layouts):
        return "krasnoyarsk"
    if _REGION_COUNTRY_MARKER.search(region):
        return "rf"
    return ""


def _reject(index: int, code: str) -> dict[str, Any]:
    return {"observation_index": index, "code": code}


def _validated_observation(
    row: Any,
    *,
    index: int,
    target_article: str,
    target_brand: str,
    target_region: str,
    target_brand_name: str | None,
    today: date,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not isinstance(row, Mapping):
        return None, _reject(index, "observation_not_object")
    article = _normalize_article(row.get("article"))
    brand = _normalize_brand(row.get("brand"))
    source = _compact(row.get("source"), limit=120)
    excerpt = _compact(row.get("source_excerpt"), limit=_MAX_EXCERPT_LENGTH)
    excerpt = _VIN_LIKE.sub("[redacted]", excerpt)
    url = _public_source_url(row.get("url"))
    observed = _observed_freshness(row.get("observed_at"), today=today)
    publication = _publication_freshness(row.get("published_at"), today=today)
    price_rub = _price(row.get("price_rub"))
    kind = _kind(row.get("offer_kind"))
    condition = _condition(row.get("condition"))
    region_scope = _region_scope(row.get("region"), target_region)
    if (
        not all((article, brand, source, excerpt, kind, condition, region_scope))
        or price_rub is None
        or url is None
        or observed is None
        or publication is None
    ):
        return None, _reject(index, "observation_fields_invalid")
    if not _contains_article(excerpt, article):
        return None, _reject(index, "article_not_in_source_excerpt")
    if not _contains_brand(excerpt, row.get("brand")):
        return None, _reject(index, "brand_not_in_source_excerpt")
    money_tokens = _money_tokens(excerpt, allowed_articles={article, target_article} if kind == "analog" else {article})
    excerpt_prices = {price for _position, price in money_tokens}
    if price_rub not in excerpt_prices:
        return None, _reject(index, "price_not_in_source_excerpt")
    if len(excerpt_prices) != 1:
        return None, _reject(index, "price_ambiguous_in_source_excerpt")
    if not _price_tied_to_article(
        excerpt,
        article=article,
        target_article=target_article,
        kind=kind,
        price_rub=price_rub,
        money_tokens=money_tokens,
    ):
        return None, _reject(index, "price_not_tied_to_article_in_source_excerpt")
    articles = {article, target_article}
    brands = (row.get("brand"), target_brand_name)
    brand_text, condition_text = _offer_scope(excerpt, article=article, articles=articles, brands=brands)
    if not _contains_brand(brand_text, brands[0], reference=target_article if kind == "analog" else None):
        return None, _reject(index, "brand_not_in_source_excerpt")
    if not _condition_supported(condition_text, condition, articles=articles, brands=brands):
        return None, _reject(index, "condition_not_in_source_excerpt")
    if kind == "original" and (article != target_article or (target_brand and brand != target_brand)):
        return None, _reject(index, "original_not_exact_target_match")
    if kind == "analog" and (article == target_article or not _contains_article(excerpt, target_article)):
        return None, _reject(index, "analog_target_cross_reference_not_in_source_excerpt")
    safe_url, source_key = url
    observed_at, observed_age_days, observation_freshness = observed
    published_at, page_age_days, price_freshness = publication
    return (
        {
            "observation_index": index,
            "article": article,
            "brand": brand,
            "price_rub": price_rub,
            "source": source,
            "source_key": source_key,
            "url": safe_url,
            "observed_at": observed_at,
            "observed_age_days": observed_age_days,
            "observation_freshness": observation_freshness,
            "published_at": published_at,
            "page_age_days": page_age_days,
            "price_freshness": price_freshness,
            "offer_kind": kind,
            "condition": condition,
            "region_scope": region_scope,
            "source_excerpt": excerpt[:400],
        },
        None,
    )


def _median_or_none(values: list[int]) -> int | float | None:
    if len(values) < 3:
        return None
    result = median(values)
    return int(result) if isinstance(result, float) and result.is_integer() else result


def _published_after_view(offer: dict[str, Any]) -> bool:
    age = offer["page_age_days"]
    return age is not None and age < offer["observed_age_days"]


def _segments(offers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_segment: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for offer in offers:
        by_segment[(offer["offer_kind"], offer["condition"], offer["region_scope"])].append(offer)
    result: list[dict[str, Any]] = []
    for kind, condition, region_scope in _SEGMENT_ORDER:
        segment_offers = by_segment[(kind, condition, region_scope)]
        current_offers = [
            offer for offer in segment_offers if condition != "unknown" and offer["price_freshness"] != "stale"
        ]
        prices = sorted(int(offer["price_rub"]) for offer in current_offers)
        comparable_skus = {(offer["article"], offer["brand"]) for offer in current_offers}
        mixed_skus = len(comparable_skus) > 1
        median_eligible = condition != "unknown" and not mixed_skus
        median_offers = current_offers if median_eligible else []
        median_price = _median_or_none([int(offer["price_rub"]) for offer in median_offers])
        dates_reliable = all(
            offer["price_freshness"] == "fresh"
            and offer["observation_freshness"] == "recent"
            and not _published_after_view(offer)
            for offer in median_offers
        )
        exclusion_reasons: dict[str, int] = {}
        if condition == "unknown" and segment_offers:
            exclusion_reasons["unknown_condition"] = len(segment_offers)
        if mixed_skus:
            exclusion_reasons["mixed_analog_skus" if kind == "analog" else "mixed_original_brands"] = len(
                current_offers
            )
        stale_page_count = sum(offer["price_freshness"] == "stale" for offer in segment_offers)
        if stale_page_count:
            exclusion_reasons["stale_published_page"] = stale_page_count
        result.append(
            {
                "offer_kind": kind,
                "condition": condition,
                "region_scope": region_scope,
                "independent_offer_count": len(segment_offers),
                "median_eligible": median_eligible,
                "median_input_offer_count": len(median_offers),
                "excluded_from_current_median_count": len(segment_offers) - len(median_offers),
                "median_exclusion_reasons": exclusion_reasons,
                "median_price_rub": median_price,
                "median_available": median_price is not None,
                "median_confidence": "unavailable" if median_price is None else "medium" if dates_reliable else "low",
                "min_price_rub": prices[0] if prices else None,
                "max_price_rub": prices[-1] if prices else None,
                "offers": segment_offers,
            }
        )
    return result


def assess_part_market(
    *,
    article: str,
    observations: list[dict[str, Any]] | None,
    brand: str | None = None,
    target_region: str = "Красноярск",
) -> dict[str, Any]:
    """Assess supplied offers on one UTC day; never search, write, or confirm fitment."""

    target_article = _normalize_article(article)
    target_brand = _normalize_brand(brand) if brand else ""
    safe_target_region = _compact(target_region, limit=_MAX_REGION_LENGTH)
    if (
        not target_article
        or safe_target_region.casefold() != "красноярск"
        or (brand is not None and (not isinstance(brand, str) or (brand.strip() and not target_brand)))
    ):
        return {"ok": False, "schema": "PartMarketAssessmentV1", "error_code": "market_target_invalid"}
    if not isinstance(observations, list) or len(observations) > _MAX_OBSERVATIONS:
        return {"ok": False, "schema": "PartMarketAssessmentV1", "error_code": "market_observations_invalid"}

    today = datetime.now(UTC).date()
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, row in enumerate(observations):
        candidate, rejection = _validated_observation(
            row,
            index=index,
            target_article=target_article,
            target_brand=target_brand,
            target_region=safe_target_region,
            target_brand_name=brand,
            today=today,
        )
        if candidate is not None:
            candidates.append(candidate)
        elif rejection is not None:
            rejected.append(rejection)

    selected: list[dict[str, Any]] = []
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for candidate in candidates:
        grouped[
            (candidate["offer_kind"], candidate["condition"], candidate["region_scope"], candidate["source_key"])
        ].append(candidate)
    for rows in grouped.values():
        rows.sort(key=lambda row: (row["observed_at"], -int(row["observation_index"])), reverse=True)
        selected.append(rows[0])
        rejected.extend(_reject(int(row["observation_index"]), "duplicate_source_in_segment") for row in rows[1:])
    selected.sort(key=lambda row: int(row["observation_index"]))
    rejected.sort(key=lambda row: int(row["observation_index"]))
    segments = _segments(selected)
    warnings = [
        "Медиана показана только при трёх независимых источниках для одного артикула и бренда в одном сегменте.",
        "Оценка не подтверждает применимость детали, наличие, закупочную стоимость или цену продажи.",
    ]
    conflicts = [str(row["observation_index"]) for row in selected if _published_after_view(row)]
    if conflicts:
        indices = ", ".join(conflicts)
        warnings.append(f"Дата публикации позже даты просмотра. Сверьте даты в строках с индексами {indices}.")
    median_count = sum(1 for segment in segments if segment["median_available"])
    return {
        "ok": bool(selected) or not observations,
        "schema": "PartMarketAssessmentV1",
        "read_only": True,
        "target": {"article": target_article, "brand": target_brand or None, "target_region": safe_target_region},
        "status": "assessed"
        if median_count
        else "insufficient_independent_offers"
        if selected
        else "no_valid_public_evidence",
        "accepted_offer_count": len(selected),
        "rejected_observation_count": len(rejected),
        "segments": segments,
        "rejected_observations": rejected,
        "warnings": warnings,
    }


__all__ = ["assess_part_market"]
