"""Read-only Manager J1 adapter for the shared legacy CRM E8 Web Research Gateway contract.

A composed, authenticated CRM client can be installed without changing the
public Manager MCP schema.  Until then the explicit local DuckDuckGo adapter
is a bounded fallback.  Both routes normalize to one compact V1 result and
remove VIN-like values before any provider invocation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import math
import re
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse

from .j1_fetch import (
    _EMBEDDED_URL,
    _VIN,
    _decode_percent_layers,
    _is_full_url_vin,
    _looks_like_vin,
    contains_sensitive,
    contains_unsafe_url,
    public_url,
    redact_sensitive,
)
from .j1_fetch import fetch_browser_document as fetch_j1_browser_page
from .vin_sources import _MAKE_SOURCE_MAP
from .work_pricing_research import PUBLIC_RESEARCH_TIMEOUT_SECONDS, _ddg_search


WEB_RESEARCH_GATEWAY_SCHEMA = "WebResearchGatewayV1"
SEARCH_WEB_MULTI_CAPABILITY = "search_web_multi"
FETCH_PAGE_EXCERPT_CAPABILITY = "fetch_page_excerpt"
FETCH_PAGE_BROWSER_CAPABILITY = "fetch_page_browser"
RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY = "research_part_public_evidence"
_LOCAL_DDG_PROVIDER = "duckduckgo"
_DEFAULT_LIMIT = 5
_MAX_LIMIT = 10
_MAX_PART_EVIDENCE_LIMIT = 5
_MAX_PART_EVIDENCE_PAGES = 2
_MAX_TIMEOUT_SECONDS = 60
_PUBLIC_PAGE_ERRORS = frozenset(
    {
        "crm_mcp_transport_failed",
        "crm_mcp_schema_discovery_failed",
        "crm_mcp_capability_failed",
        "crm_mcp_configuration_invalid",
        "crm_mcp_capability_not_allowed",
        "web_page_gateway_unavailable",
        "http_not_found",
        "http_error",
        "access_restricted",
        "rate_limited",
        "http_server_error",
        "timeout",
        "fetch_failed",
        "unsupported_media",
        "pdf_extract_failed",
        "pdf_runtime_unavailable",
        "robots_disallowed",
        "unsafe_url",
        "unsafe_redirect",
        "unsafe_dns_answer",
        "redirect_robots_disallowed",
        "robots_redirected",
        "document_too_large",
        "unsupported_content_encoding",
        "too_many_redirects",
        "fetch_rejected",
        "empty_or_dynamic",
        "requires_human",
    }
)
_J1_BROWSER_ERROR_CODES = frozenset(
    {
        "browser_binary_unavailable",
        "browser_busy",
        "browser_client_rejected",
        "browser_document_too_large",
        "browser_empty_or_dynamic",
        "browser_isolation_stale",
        "browser_isolation_unverified",
        "browser_protocol_invalid",
        "browser_proxy_invalid",
        "browser_render_failed",
        "browser_request_invalid",
        "browser_response_invalid",
        "browser_response_too_large",
        "browser_socket_invalid",
        "browser_socket_unavailable",
        "browser_timeout",
        "browser_unavailable",
        "browser_url_invalid",
        "access_restricted",
        "document_too_large",
        "empty_or_dynamic",
        "fetch_failed",
        "fetch_rejected",
        "http_error",
        "http_server_error",
        "rate_limited",
        "redirect_robots_disallowed",
        "robots_disallowed",
        "robots_redirected",
        "too_many_redirects",
        "unsafe_dns_answer",
        "unsafe_redirect",
        "unsafe_url",
        "unsupported_content_encoding",
        "unsupported_media",
        "requires_human",
    }
)
_J1_BROWSER_RETRYABLE_ERRORS = frozenset(
    {
        "browser_busy",
        "browser_isolation_stale",
        "browser_isolation_unverified",
        "browser_protocol_invalid",
        "browser_render_failed",
        "browser_response_invalid",
        "browser_response_too_large",
        "browser_socket_unavailable",
        "browser_timeout",
        "browser_unavailable",
        "fetch_failed",
        "http_server_error",
        "rate_limited",
    }
)
_VIN_LIKE_TOKEN = re.compile(
    r"(?<![A-HJ-NPR-Z0-9])(?:"
    r"[A-HJ-NPR-Z0-9]{17}"
    r"|[A-HJ-NPR-Z0-9]{3}[ ._/\\-][A-HJ-NPR-Z0-9]{14}"
    r"|[A-HJ-NPR-Z0-9]{3}[ ._/\\-][A-HJ-NPR-Z0-9]{6}[ ._/\\-][A-HJ-NPR-Z0-9]{8}"
    r")(?![A-HJ-NPR-Z0-9])",
    re.I,
)
# Trailing dots may be punctuation; a continuing domain label must match in full.
_PRIVATE_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@(?:[\w-]+\.)+[A-Z]{2,}(?![\w-]|\.+[\w-])", re.I)
_PRIVATE_PHONE = re.compile(r"(?<!\w)(?:\+7|8|7(?=9\d{2}))[\s().-]*\d{3}(?:[\s().-]*\d){7}(?!\d)")
_SOURCE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,79}")
_SOURCE_TYPES = frozenset({"oem_catalog", "price_catalog"})


class WebResearchGateway(Protocol):
    """Read-only CRM surface for public search, pages, and Manager E6 evidence."""

    def search_web_multi(
        self,
        *,
        query: str,
        limit: int = _DEFAULT_LIMIT,
        allowed_domains: Sequence[str] | None = None,
        providers: Sequence[str] | None = None,
        timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]: ...

    def research_part_public_evidence(
        self,
        *,
        query: str,
        limit: int = _DEFAULT_LIMIT,
        allowed_domains: Sequence[str] | None = None,
        providers: Sequence[str] | None = None,
        max_pages: int = 1,
        timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]: ...

    def fetch_page_excerpt(self, *, url: str, max_chars: int = 2500) -> dict[str, Any]: ...

    def fetch_page_browser(self, *, url: str, max_chars: int = 2500, wait_ms: int = 750) -> dict[str, Any]: ...


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(numeric) or not numeric.is_integer():
        return default
    return max(minimum, min(int(numeric), maximum))


def _bounded_timeout(value: Any) -> float:
    if isinstance(value, bool):
        return PUBLIC_RESEARCH_TIMEOUT_SECONDS
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return PUBLIC_RESEARCH_TIMEOUT_SECONDS
    if not math.isfinite(numeric):
        return PUBLIC_RESEARCH_TIMEOUT_SECONDS
    return min(numeric, _MAX_TIMEOUT_SECONDS) if numeric > 0 else 1.0


def _compact(value: Any, *, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _contains_private_contact(value: Any) -> bool:
    decoded = _decode_percent_layers(str(value or ""))
    return bool(_PRIVATE_EMAIL.search(decoded) or _PRIVATE_PHONE.search(decoded))


def _public_page_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url or len(url) > 2048 or _VIN_LIKE_TOKEN.search(unquote(unquote(url))) or _contains_private_contact(url):
        return ""
    if not public_url(url):
        return ""
    return url


def _public_page_text(value: Any, *, limit: int) -> tuple[str, bool]:
    text = " ".join(str(value or "").split())
    redacted, count = _VIN_LIKE_TOKEN.subn("[vin-redacted]", text)
    return redact_sensitive(redacted, limit=limit, include_vin=False), bool(count)


def redact_vin_like_text(value: Any, *, limit: int = 1000) -> tuple[str, int]:
    """Remove every full VIN-like token before it leaves Manager."""

    raw = _decode_percent_layers(str(value or ""))
    replacements = 0
    document_paths = []
    for url_match in _EMBEDDED_URL.finditer(raw):
        url = url_match.group().rstrip(".,;)]}")
        if public_url(url):
            parsed = urlparse(url)
            start = url_match.start() + len(parsed.scheme) + 3 + len(parsed.netloc)
            document_paths.append((start, start + len(parsed.path)))

    def replace(match: re.Match[str]) -> str:
        nonlocal replacements
        token = match.group()
        first = re.split(r"[ ._/\\-]", token, maxsplit=1)
        # Preserve a known make plus article, without exempting arbitrary
        # alphabetic VIN prefixes such as WBAFR followed by twelve digits.
        brand_article = len(first) > 1 and len(first[0]) > 4 and first[0].upper() in _MAKE_SOURCE_MAP
        # A bulletin filename can reach 17 characters only by consuming .pdf.
        # Keep this URL-specific exception out of free text and DNS labels.
        document_name = not _is_full_url_vin(token) and any(
            start <= match.start() and match.end() <= end for start, end in document_paths
        )
        if not _looks_like_vin(token) or brand_article or document_name:
            return token
        replacements += 1
        return " "

    # Redact the complete decoded input before applying the public query cap.
    # Use J1's shared split-VIN recognizer, including arbitrary separators.
    sanitized = _VIN.sub(replace, raw)
    return _compact(sanitized, limit=limit), replacements


def _sanitize_query(value: Any) -> tuple[str, int]:
    return redact_vin_like_text(value)


def _normalize_domain(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"//{raw}")
    except ValueError:
        return ""
    return str(parsed.hostname or "").casefold().rstrip(".")


def _normalize_domains(values: Sequence[str] | None) -> list[str]:
    raw_values: Sequence[str] = [values] if isinstance(values, str) else (values or [])
    return sorted({domain for value in raw_values if (domain := _normalize_domain(value))})


def _normalize_providers(values: Sequence[str] | None) -> list[str]:
    raw_values: Sequence[str] = [values] if isinstance(values, str) else (values or [])
    return list(
        dict.fromkeys(_compact(value, limit=40).casefold() for value in raw_values if _compact(value, limit=40))
    )


def _result_hostname(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if parsed.hostname and parsed.hostname.casefold() in {"duckduckgo.com", "www.duckduckgo.com"}:
            wrapped = parse_qs(parsed.query).get("uddg", [])
            if parsed.path.startswith("/l/") and len(wrapped) == 1:
                parsed = urlparse(unquote(wrapped[0]))
    except ValueError:
        return ""
    return str(parsed.hostname or "").casefold().rstrip(".")


def _domain_allowed(url: str, allowed_domains: Sequence[str]) -> bool:
    if not allowed_domains:
        return True
    host = _result_hostname(url)
    return bool(host) and any(host == domain or host.endswith("." + domain) for domain in allowed_domains)


def _compact_provider_attempts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    attempts: list[dict[str, Any]] = []
    for row in value[:_MAX_LIMIT]:
        if not isinstance(row, Mapping):
            continue
        provider = _compact(row.get("provider"), limit=40)
        status = _compact(row.get("status"), limit=40)
        if not provider and not status:
            continue
        attempt: dict[str, Any] = {"provider": provider or "unknown", "status": status or "unknown"}
        for field in ("result_count", "added_count", "article_filtered_count", "status_code"):
            if isinstance(row.get(field), int) and not isinstance(row.get(field), bool):
                attempt[field] = max(0, min(int(row[field]), 599 if field == "status_code" else _MAX_LIMIT))
        if isinstance(row.get("retryable"), bool):
            attempt["retryable"] = row["retryable"]
        for field in ("network_request_count", "elapsed_ms"):
            if type(row.get(field)) is int and 0 <= row[field] <= 1000000:
                attempt[field] = row[field]
        code = row.get("error_code")
        if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
            attempt["error_code"] = code
        reason = _compact(row.get("reason"), limit=80)
        if reason:
            attempt["reason"] = reason
        attempts.append(attempt)
    return attempts


def _compact_execution(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    execution: dict[str, Any] = {}
    for field in ("attempt_count", "provider_network_attempt_count", "network_request_count", "elapsed_ms"):
        if type(value.get(field)) is int and 0 <= value[field] <= 1000000:
            execution[field] = value[field]
    if value.get("scope") in {"provider_http", "page_http", "guarded_static_pdf"}:
        execution["scope"] = value["scope"]
    if value.get("completeness") in {"complete", "partial", "unavailable"}:
        execution["completeness"] = value["completeness"]
    if value.get("completeness_scope") in {"bounded_provider_cascade", "static_text_excerpt"}:
        execution["completeness_scope"] = value["completeness_scope"]
    if type(value.get("reused")) is bool:
        execution["reused"] = value["reused"]
    return execution


def _compact_results(raw_results: Any, *, allowed_domains: Sequence[str], limit: int) -> list[dict[str, Any]]:
    if not isinstance(raw_results, list):
        return []
    results: list[dict[str, Any]] = []
    for row in raw_results:
        if not isinstance(row, Mapping):
            continue
        url = _compact(row.get("url"), limit=2048)
        if not _public_page_url(url) or not _domain_allowed(url, allowed_domains):
            continue
        title, _ = _public_page_text(row.get("title"), limit=140)
        snippet, _ = _public_page_text(row.get("snippet"), limit=240)
        result: dict[str, Any] = {
            "title": title,
            "url": url,
            "snippet": snippet,
            "provider": _compact(row.get("provider"), limit=40) or _LOCAL_DDG_PROVIDER,
        }
        source = _compact(row.get("source") or row.get("domain") or _result_hostname(url), limit=100)
        if source:
            result["source"] = source
        domain = _compact(row.get("domain"), limit=253)
        if domain:
            result["domain"] = domain
        source_id = _compact(row.get("source_id"), limit=80)
        source_type = _compact(row.get("source_type"), limit=40).casefold()
        if row.get("source_authorized") is True and _SOURCE_ID.fullmatch(source_id) and source_type in _SOURCE_TYPES:
            result.update(
                {
                    "source_id": source_id,
                    "source_type": source_type,
                    "source_authorized": True,
                }
            )
        results.append(result)
        if len(results) >= limit:
            break
    return results


def _gateway_response(
    *,
    ok: bool,
    query: str,
    results: list[dict[str, Any]],
    allowed_domains: list[str],
    provider_order: list[str],
    providers: list[dict[str, Any]],
    fallback_used: bool,
    adapter: str,
    capability: str,
    vin_redacted: bool,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": ok,
        "schema": WEB_RESEARCH_GATEWAY_SCHEMA,
        "capability": capability,
        "adapter": adapter,
        "query": query,
        "results": results,
        "allowed_domains": allowed_domains,
        "provider_order": provider_order,
        "providers": providers,
        "fallback_used": fallback_used,
        "read_only": True,
        "vin_redacted": vin_redacted,
    }
    if error is not None:
        result["error"] = error
    return result


def _invalid_query_response(
    *,
    allowed_domains: list[str],
    provider_order: list[str],
    adapter: str,
    capability: str,
    vin_redacted: bool,
    fallback_used: bool,
) -> dict[str, Any]:
    return _gateway_response(
        ok=False,
        query="",
        results=[],
        allowed_domains=allowed_domains,
        provider_order=provider_order,
        providers=[],
        fallback_used=fallback_used,
        adapter=adapter,
        capability=capability,
        vin_redacted=vin_redacted,
        error={
            "code": "vin_like_query_rejected" if vin_redacted else "web_research_query_required",
            "retryable": False,
        },
    )


def _private_query_failure(query: str, *, capability: str, adapter: str) -> dict[str, Any] | None:
    # VIN removal remains supported; reject other private data before truncating
    # or handing a query to either an injected adapter or the local fallback.
    decoded = _decode_percent_layers(str(query or ""))
    without_vin, _removed = redact_vin_like_text(decoded, limit=len(decoded))
    if _contains_private_contact(query):
        code = "web_research_personal_contact_rejected"
    elif contains_sensitive(without_vin, include_vin=False) or contains_unsafe_url(without_vin):
        code = "web_research_private_query_rejected"
    else:
        return None
    return _gateway_response(
        ok=False,
        query="",
        results=[],
        allowed_domains=[],
        provider_order=[],
        providers=[],
        fallback_used=False,
        adapter=adapter,
        capability=capability,
        vin_redacted=False,
        error={"code": code, "retryable": False},
    )


def normalize_web_research_response(
    payload: Any,
    *,
    query: str,
    limit: int,
    allowed_domains: Sequence[str] | None = None,
    adapter: str = "capability_adapter",
    capability: str = SEARCH_WEB_MULTI_CAPABILITY,
    vin_redacted: bool = False,
) -> dict[str, Any]:
    """Normalize plain CRM Web Research Gateway data or an ``invoke_web_research`` envelope to V1."""

    if failure := _private_query_failure(query, capability=capability, adapter=adapter):
        return failure
    safe_query, removed = _sanitize_query(query)
    normalized_domains = _normalize_domains(allowed_domains)
    normalized_limit = _bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_LIMIT)
    redacted = vin_redacted or bool(removed)
    envelope = payload if isinstance(payload, Mapping) else {}
    if envelope.get("ok") is False:
        raw_error = envelope.get("error")
        error = dict(raw_error) if isinstance(raw_error, Mapping) else {}
        return _gateway_response(
            ok=False,
            query=safe_query,
            results=[],
            allowed_domains=normalized_domains,
            provider_order=[],
            providers=[],
            fallback_used=bool(envelope.get("fallback_used")),
            adapter=adapter,
            capability=capability,
            vin_redacted=redacted,
            error={
                "code": _compact(error.get("code"), limit=80) or "web_research_gateway_failed",
                "retryable": bool(error.get("retryable", True)),
            },
        )
    data = envelope.get("data", payload)
    if isinstance(data, Mapping) and data.get("ok") is False:
        return normalize_web_research_response(
            data,
            query=safe_query,
            limit=normalized_limit,
            allowed_domains=normalized_domains,
            adapter=adapter,
            capability=capability,
            vin_redacted=redacted,
        )
    if not isinstance(data, Mapping) or not isinstance(data.get("results"), list):
        return _gateway_response(
            ok=False,
            query=safe_query,
            results=[],
            allowed_domains=normalized_domains,
            provider_order=[],
            providers=[],
            fallback_used=False,
            adapter=adapter,
            capability=capability,
            vin_redacted=redacted,
            error={"code": "web_research_gateway_invalid_response", "retryable": False},
        )
    response = _gateway_response(
        ok=True,
        query=safe_query,
        results=_compact_results(data.get("results"), allowed_domains=normalized_domains, limit=normalized_limit),
        allowed_domains=normalized_domains,
        provider_order=_normalize_providers(data.get("provider_order")),
        providers=_compact_provider_attempts(data.get("providers")),
        fallback_used=bool(data.get("fallback_used")),
        adapter=adapter,
        capability=capability,
        vin_redacted=redacted or bool(data.get("vin_redacted")),
    )
    response["acquisition_method"] = "search_index"
    if execution := _compact_execution(data.get("execution")):
        response["execution"] = execution
    response["outcome"] = (
        "results_found"
        if response["results"]
        else "empty_result"
        if any(p.get("status") == "success" for p in response["providers"])
        else "search_unavailable"
        if response["providers"]
        else "empty_result"
    )
    return response


def _page_failure(capability: str, *, code: str, retryable: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "schema": WEB_RESEARCH_GATEWAY_SCHEMA,
        "capability": capability,
        "read_only": True,
        "error": {"code": code, "retryable": retryable},
    }


def normalize_web_page_response(payload: Any, *, capability: str, url: str, max_chars: int) -> dict[str, Any]:
    """Return only bounded, public page evidence from a legacy CRM E8 raw result."""

    safe_url = _public_page_url(url)
    if not safe_url:
        return _page_failure(capability, code="web_page_url_invalid")
    envelope = payload if isinstance(payload, Mapping) else {}
    if envelope.get("ok") is False:
        error = envelope.get("error")
        raw_code = error.get("code") if isinstance(error, Mapping) else ""
        code = raw_code if isinstance(raw_code, str) and raw_code in _PUBLIC_PAGE_ERRORS else "web_page_gateway_failed"
        result = _page_failure(
            capability,
            code=code,
            retryable=error["retryable"]
            if isinstance(error, Mapping) and type(error.get("retryable")) is bool
            else code
            in {
                "crm_mcp_transport_failed",
                "crm_mcp_schema_discovery_failed",
                "crm_mcp_capability_failed",
                "timeout",
                "fetch_failed",
                "rate_limited",
                "http_server_error",
                "web_page_gateway_failed",
            },
        )
        status = envelope.get("status_code")
        result["status_code"] = status if type(status) is int and 0 <= status <= 599 else 0
        mime = envelope.get("content_type")
        result["content_type"] = (
            mime if isinstance(mime, str) and re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime) else ""
        )
        result["cause_unknown"] = bool(envelope.get("cause_unknown")) or code in {
            "crm_mcp_capability_failed",
            "web_page_gateway_failed",
        }
        result["acquisition_method"] = "unavailable"
        if execution := _compact_execution(envelope.get("execution")):
            result["execution"] = execution
        return result
    data = envelope.get("data") if isinstance(envelope.get("data"), Mapping) else envelope
    if not isinstance(data, Mapping) or data.get("ok") is not True:
        return _page_failure(capability, code="web_page_response_invalid")
    final_url = _public_page_url(data.get("final_url") or safe_url)
    if not final_url:
        return _page_failure(capability, code="web_page_response_invalid")
    title, title_redacted = _public_page_text(data.get("title"), limit=200)
    bounded_chars = _bounded_int(max_chars, default=2500, minimum=1, maximum=8000)
    raw_effective = data.get("effective_chars")
    if type(raw_effective) is int and raw_effective > 0:
        bounded_chars = min(bounded_chars, raw_effective)
    raw_excerpt = str(data.get("excerpt") or "")
    excerpt, excerpt_redacted = _public_page_text(
        data.get("excerpt"),
        limit=bounded_chars,
    )
    raw_flags = data.get("access_flags")
    flags = [
        _compact(flag, limit=40)
        for flag in (raw_flags[:10] if isinstance(raw_flags, list) else [])
        if _compact(flag, limit=40)
    ]
    links: list[dict[str, str]] = []
    raw_links = data.get("links")
    for row in raw_links[:25] if isinstance(raw_links, list) else []:
        if not isinstance(row, Mapping):
            continue
        link_url = _public_page_url(row.get("url"))
        if not link_url:
            continue
        link_text, _ = _public_page_text(row.get("text"), limit=160)
        links.append({"url": link_url, "text": link_text, "domain": _result_hostname(link_url)})
    raw_status = data.get("status_code")
    status_code = raw_status if type(raw_status) is int and 0 <= raw_status <= 599 else 0
    result = {
        "ok": True,
        "schema": WEB_RESEARCH_GATEWAY_SCHEMA,
        "capability": capability,
        "read_only": True,
        "url": safe_url,
        "final_url": final_url,
        "domain": _result_hostname(final_url),
        "title": title,
        "excerpt": excerpt,
        "links": links,
        "access_flags": flags,
        "requires_human": bool(data.get("requires_human")),
        "status_code": status_code,
        "mode": "browser" if capability == FETCH_PAGE_BROWSER_CAPABILITY else "http_excerpt",
        "vin_redacted": bool(data.get("vin_redacted")) or title_redacted or excerpt_redacted,
        "content_type": _compact(data.get("content_type"), limit=100),
        "requested_chars": _bounded_int(
            data.get("requested_chars", max_chars), default=2500, minimum=1, maximum=100000
        ),
        "effective_chars": bounded_chars,
        "excerpt_limit_chars": bounded_chars,
        "received_chars": len(raw_excerpt),
        "delivered_chars": len(excerpt),
        "truncated": bool(data.get("truncated"))
        or raw_excerpt.endswith("...<truncated>")
        or len(" ".join(raw_excerpt.split())) > bounded_chars,
        "extraction_method": _compact(data.get("extraction_method"), limit=40),
        "acquisition_method": data.get("acquisition_method")
        if data.get("acquisition_method")
        in {"live_http", "guarded_static_pdf", "browser_dom", "cached", "search_index"}
        else "unknown",
        "retrieved_at": _compact(data.get("retrieved_at"), limit=40),
    }
    if type(data.get("extracted_chars")) is int and 0 <= data["extracted_chars"] <= 2000000:
        result["extracted_chars"] = data["extracted_chars"]
    if execution := _compact_execution(data.get("execution")):
        execution["completeness"] = "partial" if result["truncated"] else "complete"
        execution["completeness_scope"] = "static_text_excerpt"
        result["execution"] = execution
    return result


class CapabilityWebResearchGatewayAdapter:
    """Injectable client for legacy CRM E8 capabilities; it does not create a transport."""

    def __init__(self, invoke: Callable[[str, dict[str, Any]], Any]) -> None:
        self._invoke = invoke

    def _call(
        self,
        *,
        capability: str,
        query: str,
        limit: int,
        allowed_domains: Sequence[str] | None,
        providers: Sequence[str] | None,
        timeout_seconds: float,
        max_pages: int | None = None,
    ) -> dict[str, Any]:
        if failure := _private_query_failure(query, capability=capability, adapter="capability_adapter"):
            return failure
        safe_query, removed = _sanitize_query(query)
        normalized_domains = _normalize_domains(allowed_domains)
        normalized_providers = _normalize_providers(providers)
        if not safe_query:
            return _invalid_query_response(
                allowed_domains=normalized_domains,
                provider_order=normalized_providers,
                adapter="capability_adapter",
                capability=capability,
                vin_redacted=bool(removed),
                fallback_used=False,
            )
        arguments: dict[str, Any] = {"query": safe_query, "limit": limit}
        if normalized_domains:
            arguments["allowed_domains"] = normalized_domains
        if normalized_providers:
            arguments["providers"] = normalized_providers
        if max_pages is not None:
            arguments["max_pages"] = max_pages
        _ = _bounded_timeout(timeout_seconds)  # Reserved for an authenticated transport implementation.
        try:
            payload = self._invoke(capability, arguments)
        except (OSError, TimeoutError, ValueError, RuntimeError):
            return _gateway_response(
                ok=False,
                query=safe_query,
                results=[],
                allowed_domains=normalized_domains,
                provider_order=normalized_providers,
                providers=[],
                fallback_used=False,
                adapter="capability_adapter",
                capability=capability,
                vin_redacted=bool(removed),
                error={"code": "web_research_transport_failed", "retryable": True},
            )
        return normalize_web_research_response(
            payload,
            query=safe_query,
            limit=limit,
            allowed_domains=normalized_domains,
            adapter="capability_adapter",
            capability=capability,
            vin_redacted=bool(removed),
        )

    def search_web_multi(
        self,
        *,
        query: str,
        limit: int = _DEFAULT_LIMIT,
        allowed_domains: Sequence[str] | None = None,
        providers: Sequence[str] | None = None,
        timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        return self._call(
            capability=SEARCH_WEB_MULTI_CAPABILITY,
            query=query,
            limit=_bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_LIMIT),
            allowed_domains=allowed_domains,
            providers=providers,
            timeout_seconds=timeout_seconds,
        )

    def research_part_public_evidence(
        self,
        *,
        query: str,
        limit: int = _DEFAULT_LIMIT,
        allowed_domains: Sequence[str] | None = None,
        providers: Sequence[str] | None = None,
        max_pages: int = 1,
        timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        return self._call(
            capability=RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
            query=query,
            limit=_bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_PART_EVIDENCE_LIMIT),
            allowed_domains=allowed_domains,
            providers=providers,
            timeout_seconds=timeout_seconds,
            max_pages=_bounded_int(max_pages, default=1, minimum=0, maximum=_MAX_PART_EVIDENCE_PAGES),
        )

    def _call_page(self, *, capability: str, url: str, max_chars: int, wait_ms: int | None = None) -> dict[str, Any]:
        safe_url = _public_page_url(url)
        if not safe_url:
            return _page_failure(capability, code="web_page_url_invalid")
        bounded_chars = _bounded_int(max_chars, default=2500, minimum=1, maximum=8000)
        arguments: dict[str, Any] = {"url": safe_url, "max_chars": bounded_chars}
        if wait_ms is not None:
            arguments["wait_ms"] = _bounded_int(wait_ms, default=750, minimum=0, maximum=5000)
        try:
            payload = self._invoke(capability, arguments)
        except Exception:  # noqa: BLE001 - do not expose transport or upstream details.
            return _page_failure(capability, code="web_page_gateway_failed", retryable=True)
        result = normalize_web_page_response(payload, capability=capability, url=safe_url, max_chars=bounded_chars)
        if (
            capability == FETCH_PAGE_EXCERPT_CAPABILITY
            and result.get("ok") is False
            and result.get("cause_unknown") is False
            and result["error"]["code"] == "unsupported_media"
            and result.get("status_code") == 200
            and result.get("content_type") == "application/pdf"
        ):
            upstream_execution = result.get("execution")
            try:
                from .j1_fetch import fetch_document

                fetched = fetch_document(safe_url, allow_browser=False)
            except (ImportError, OSError):
                fetched = {"ok": False, "error": "pdf_runtime_unavailable"}
            except Exception:  # noqa: BLE001 - guarded extractor failures never expose internals.
                fetched = {"ok": False, "error": "pdf_extract_failed"}
            if isinstance(fetched, Mapping) and fetched.get("ok") is True and fetched.get("kind") == "pdf":
                text = str(fetched.get("text") or "")
                result = normalize_web_page_response(
                    {
                        "ok": True,
                        "data": {
                            "ok": True,
                            "final_url": fetched.get("url"),
                            "title": fetched.get("title"),
                            "excerpt": text[:bounded_chars],
                            "status_code": 200,
                            "content_type": "application/pdf",
                            "truncated": len(text) > bounded_chars,
                            "extracted_chars": len(text),
                            "extraction_method": fetched.get("extraction_method"),
                            "acquisition_method": "guarded_static_pdf",
                            "retrieved_at": datetime.now(UTC).isoformat(),
                        },
                    },
                    capability=capability,
                    url=safe_url,
                    max_chars=bounded_chars,
                )
            else:
                raw_code = fetched.get("error") if isinstance(fetched, Mapping) else None
                code = (
                    raw_code
                    if isinstance(raw_code, str) and raw_code in _PUBLIC_PAGE_ERRORS
                    else "pdf_runtime_unavailable"
                    if raw_code == "ocr_unavailable"
                    else "pdf_extract_failed"
                )
                result = normalize_web_page_response(
                    {
                        "ok": False,
                        "error": {
                            "code": code,
                            "retryable": code in {"fetch_failed", "http_server_error", "rate_limited", "timeout"},
                        },
                    },
                    capability=capability,
                    url=safe_url,
                    max_chars=bounded_chars,
                )
            if isinstance(upstream_execution, Mapping):
                # This stage counts only the first HTML-reader request, not
                # unknown requests or retries inside the guarded PDF reader.
                result["upstream_execution"] = dict(upstream_execution)
        result["requested_chars"] = _bounded_int(max_chars, default=2500, minimum=1, maximum=100000)
        result.setdefault("effective_chars", bounded_chars)
        return result

    def fetch_page_excerpt(self, *, url: str, max_chars: int = 2500) -> dict[str, Any]:
        return self._call_page(capability=FETCH_PAGE_EXCERPT_CAPABILITY, url=url, max_chars=max_chars)

    def fetch_page_browser(self, *, url: str, max_chars: int = 2500, wait_ms: int = 750) -> dict[str, Any]:
        return self._call_page(
            capability=FETCH_PAGE_BROWSER_CAPABILITY,
            url=url,
            max_chars=max_chars,
            wait_ms=wait_ms,
        )


class DuckDuckGoWebResearchGateway:
    """Explicit local fallback while no authenticated CRM client is installed."""

    def __init__(self, search: Callable[..., dict[str, Any]] = _ddg_search) -> None:
        self._search = search

    def _call(
        self,
        *,
        capability: str,
        query: str,
        limit: int,
        allowed_domains: Sequence[str] | None,
        providers: Sequence[str] | None,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        if failure := _private_query_failure(query, capability=capability, adapter="local_duckduckgo_fallback"):
            return failure
        safe_query, removed = _sanitize_query(query)
        normalized_domains = _normalize_domains(allowed_domains)
        if not safe_query:
            return _invalid_query_response(
                allowed_domains=normalized_domains,
                provider_order=[_LOCAL_DDG_PROVIDER],
                adapter="local_duckduckgo_fallback",
                capability=capability,
                vin_redacted=bool(removed),
                fallback_used=True,
            )
        _ = _normalize_providers(providers)
        try:
            payload = self._search(safe_query, timeout_seconds=_bounded_timeout(timeout_seconds))
        except (OSError, TimeoutError, ValueError) as exc:
            local_capacity_failure = (
                isinstance(exc, URLError)
                and not isinstance(exc, HTTPError)
                and exc.reason in ("provider_transport_busy", "provider_transport_unavailable")
            )
            return _gateway_response(
                ok=False,
                query=safe_query,
                results=[],
                allowed_domains=normalized_domains,
                provider_order=[_LOCAL_DDG_PROVIDER],
                providers=[{"provider": _LOCAL_DDG_PROVIDER, "status": "failed"}],
                fallback_used=True,
                adapter="local_duckduckgo_fallback",
                capability=capability,
                vin_redacted=bool(removed),
                error={"code": "web_search_provider_failed", "retryable": not local_capacity_failure},
            )
        result = normalize_web_research_response(
            payload,
            query=safe_query,
            limit=limit,
            allowed_domains=normalized_domains,
            adapter="local_duckduckgo_fallback",
            capability=capability,
            vin_redacted=bool(removed),
        )
        result["provider_order"] = [_LOCAL_DDG_PROVIDER]
        result["providers"] = [
            {
                "provider": _LOCAL_DDG_PROVIDER,
                "status": "success" if result["ok"] else "failed",
                "result_count": len(result["results"]),
            }
        ]
        result["fallback_used"] = True
        return result

    def search_web_multi(
        self,
        *,
        query: str,
        limit: int = _DEFAULT_LIMIT,
        allowed_domains: Sequence[str] | None = None,
        providers: Sequence[str] | None = None,
        timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        return self._call(
            capability=SEARCH_WEB_MULTI_CAPABILITY,
            query=query,
            limit=_bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_LIMIT),
            allowed_domains=allowed_domains,
            providers=providers,
            timeout_seconds=timeout_seconds,
        )

    def research_part_public_evidence(
        self,
        *,
        query: str,
        limit: int = _DEFAULT_LIMIT,
        allowed_domains: Sequence[str] | None = None,
        providers: Sequence[str] | None = None,
        max_pages: int = 1,
        timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        _ = _bounded_int(max_pages, default=1, minimum=0, maximum=_MAX_PART_EVIDENCE_PAGES)
        return self._call(
            capability=RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
            query=query,
            limit=_bounded_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=_MAX_PART_EVIDENCE_LIMIT),
            allowed_domains=allowed_domains,
            providers=providers,
            timeout_seconds=timeout_seconds,
        )

    def fetch_page_excerpt(self, *, url: str, max_chars: int = 2500) -> dict[str, Any]:
        return _page_failure(FETCH_PAGE_EXCERPT_CAPABILITY, code="web_page_gateway_unavailable")

    def fetch_page_browser(self, *, url: str, max_chars: int = 2500, wait_ms: int = 750) -> dict[str, Any]:
        return _page_failure(FETCH_PAGE_BROWSER_CAPABILITY, code="web_page_gateway_unavailable")


_DEFAULT_GATEWAY: WebResearchGateway = DuckDuckGoWebResearchGateway()


def install_web_research_gateway(gateway: WebResearchGateway | None) -> None:
    """Install an authenticated CRM client during process composition only."""

    global _DEFAULT_GATEWAY
    _DEFAULT_GATEWAY = gateway if gateway is not None else DuckDuckGoWebResearchGateway()


def _safe_boundary_result(
    result: Any,
    *,
    query: str,
    vin_redacted: bool,
    capability: str,
    allowed_domains: list[str],
    provider_order: list[str],
) -> dict[str, Any]:
    if not isinstance(result, dict):
        return _gateway_response(
            ok=False,
            query=query,
            results=[],
            allowed_domains=allowed_domains,
            provider_order=provider_order,
            providers=[],
            fallback_used=False,
            adapter="gateway_boundary",
            capability=capability,
            vin_redacted=vin_redacted,
            error={"code": "web_research_gateway_invalid_response", "retryable": False},
        )
    result["query"] = query
    result["vin_redacted"] = bool(result.get("vin_redacted")) or vin_redacted
    result["capability"] = capability
    return result


def _gateway_failure_response(
    *,
    query: str,
    vin_redacted: bool,
    capability: str,
    allowed_domains: list[str],
    provider_order: list[str],
) -> dict[str, Any]:
    return _gateway_response(
        ok=False,
        query=query,
        results=[],
        allowed_domains=allowed_domains,
        provider_order=provider_order,
        providers=[],
        fallback_used=False,
        adapter="gateway_boundary",
        capability=capability,
        vin_redacted=vin_redacted,
        error={"code": "web_research_gateway_failed", "retryable": True},
    )


def search_web_multi(
    *,
    query: str,
    limit: int = _DEFAULT_LIMIT,
    allowed_domains: Sequence[str] | None = None,
    providers: Sequence[str] | None = None,
    timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Call generic CRM Web Research Gateway search through the installed read-only adapter."""

    if failure := _private_query_failure(query, capability=SEARCH_WEB_MULTI_CAPABILITY, adapter="gateway_boundary"):
        return failure
    safe_query, removed = _sanitize_query(query)
    domains = _normalize_domains(allowed_domains)
    provider_order = _normalize_providers(providers)
    if not safe_query:
        return _invalid_query_response(
            allowed_domains=domains,
            provider_order=provider_order,
            adapter="gateway_boundary",
            capability=SEARCH_WEB_MULTI_CAPABILITY,
            vin_redacted=bool(removed),
            fallback_used=False,
        )
    try:
        result = _DEFAULT_GATEWAY.search_web_multi(
            query=safe_query,
            limit=limit,
            allowed_domains=domains,
            providers=provider_order,
            timeout_seconds=timeout_seconds,
        )
        return _safe_boundary_result(
            result,
            query=safe_query,
            vin_redacted=bool(removed),
            capability=SEARCH_WEB_MULTI_CAPABILITY,
            allowed_domains=domains,
            provider_order=provider_order,
        )
    except Exception:  # noqa: BLE001 - an injected gateway must not expose provider errors.
        return _gateway_failure_response(
            query=safe_query,
            vin_redacted=bool(removed),
            capability=SEARCH_WEB_MULTI_CAPABILITY,
            allowed_domains=domains,
            provider_order=provider_order,
        )


def _fetch_public_page(*, capability: str, url: str, max_chars: int, wait_ms: int | None = None) -> dict[str, Any]:
    safe_url = _public_page_url(url)
    if not safe_url:
        return _page_failure(capability, code="web_page_url_invalid")
    method_name = "fetch_page_browser" if capability == FETCH_PAGE_BROWSER_CAPABILITY else "fetch_page_excerpt"
    method = getattr(_DEFAULT_GATEWAY, method_name, None)
    if not callable(method):
        return _page_failure(capability, code="web_page_gateway_unavailable")
    arguments: dict[str, Any] = {
        "url": safe_url,
        "max_chars": _bounded_int(max_chars, default=2500, minimum=1, maximum=8000),
    }
    if wait_ms is not None:
        arguments["wait_ms"] = _bounded_int(wait_ms, default=750, minimum=0, maximum=5000)
    try:
        return normalize_web_page_response(
            method(**arguments),
            capability=capability,
            url=safe_url,
            max_chars=arguments["max_chars"],
        )
    except Exception:  # noqa: BLE001 - do not expose gateway or upstream details.
        return _page_failure(capability, code="web_page_gateway_failed", retryable=True)


def fetch_page_excerpt(*, url: str, max_chars: int = 2500) -> dict[str, Any]:
    """Read one bounded public page through the installed legacy CRM E8 adapter."""

    return _fetch_public_page(capability=FETCH_PAGE_EXCERPT_CAPABILITY, url=url, max_chars=max_chars)


def fetch_page_browser(*, url: str, max_chars: int = 2500, wait_ms: int = 750) -> dict[str, Any]:
    """Render one public page through the release-attested J1 browser."""

    safe_url = _public_page_url(url)
    if not safe_url:
        return _page_failure(FETCH_PAGE_BROWSER_CAPABILITY, code="web_page_url_invalid")
    bounded_chars = _bounded_int(max_chars, default=2500, minimum=1, maximum=8000)
    # ``wait_ms`` remains a bounded compatibility hint in the public MCP
    # schema.  The isolated renderer owns its fixed, bounded virtual-time
    # policy; callers cannot extend its execution or inject Chromium flags.
    _bounded_int(wait_ms, default=750, minimum=0, maximum=5000)
    try:
        rendered = fetch_j1_browser_page(safe_url, max_chars=bounded_chars)
    except Exception:  # noqa: BLE001 - renderer details stay behind the public boundary.
        return _page_failure(
            FETCH_PAGE_BROWSER_CAPABILITY,
            code="browser_render_failed",
            retryable=True,
        )
    if not isinstance(rendered, Mapping) or rendered.get("ok") is not True:
        raw_code = rendered.get("error") if isinstance(rendered, Mapping) else ""
        code = (
            raw_code if isinstance(raw_code, str) and raw_code in _J1_BROWSER_ERROR_CODES else "browser_render_failed"
        )
        if code == "unsafe_url":
            code = "web_page_url_invalid"
        retryable = (
            bool(rendered.get("retryable"))
            if isinstance(rendered, Mapping) and "retryable" in rendered
            else code in _J1_BROWSER_RETRYABLE_ERRORS
        )
        return _page_failure(FETCH_PAGE_BROWSER_CAPABILITY, code=code, retryable=retryable)
    return normalize_web_page_response(
        {
            "ok": True,
            "final_url": rendered.get("url") or safe_url,
            "title": rendered.get("title"),
            "excerpt": rendered.get("text"),
            "links": [],
            "access_flags": [],
            "requires_human": False,
            "status_code": 0,
        },
        capability=FETCH_PAGE_BROWSER_CAPABILITY,
        url=safe_url,
        max_chars=bounded_chars,
    )


def research_part_public_evidence(
    *,
    query: str,
    limit: int = _DEFAULT_LIMIT,
    allowed_domains: Sequence[str] | None = None,
    providers: Sequence[str] | None = None,
    max_pages: int = 1,
    timeout_seconds: float = PUBLIC_RESEARCH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Prefer CRM Web Research Gateway part evidence; use generic search only for a legacy adapter."""

    if failure := _private_query_failure(
        query, capability=RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY, adapter="gateway_boundary"
    ):
        return failure
    safe_query, removed = _sanitize_query(query)
    domains = _normalize_domains(allowed_domains)
    provider_order = _normalize_providers(providers)
    if not safe_query:
        return _invalid_query_response(
            allowed_domains=domains,
            provider_order=provider_order,
            adapter="gateway_boundary",
            capability=RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
            vin_redacted=bool(removed),
            fallback_used=False,
        )
    try:
        method = getattr(_DEFAULT_GATEWAY, "research_part_public_evidence", None)
        if callable(method):
            result = method(
                query=safe_query,
                limit=limit,
                allowed_domains=domains,
                providers=provider_order,
                max_pages=max_pages,
                timeout_seconds=timeout_seconds,
            )
        else:
            result = _DEFAULT_GATEWAY.search_web_multi(
                query=safe_query,
                limit=limit,
                allowed_domains=domains,
                providers=provider_order,
                timeout_seconds=timeout_seconds,
            )
            if isinstance(result, dict):
                result["capability_fallback_used"] = True
        return _safe_boundary_result(
            result,
            query=safe_query,
            vin_redacted=bool(removed),
            capability=RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
            allowed_domains=domains,
            provider_order=provider_order,
        )
    except Exception:  # noqa: BLE001 - an injected gateway must not expose provider errors.
        return _gateway_failure_response(
            query=safe_query,
            vin_redacted=bool(removed),
            capability=RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
            allowed_domains=domains,
            provider_order=provider_order,
        )


__all__ = [
    "FETCH_PAGE_BROWSER_CAPABILITY",
    "FETCH_PAGE_EXCERPT_CAPABILITY",
    "RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY",
    "SEARCH_WEB_MULTI_CAPABILITY",
    "WEB_RESEARCH_GATEWAY_SCHEMA",
    "CapabilityWebResearchGatewayAdapter",
    "DuckDuckGoWebResearchGateway",
    "WebResearchGateway",
    "fetch_page_browser",
    "fetch_page_excerpt",
    "install_web_research_gateway",
    "normalize_web_page_response",
    "normalize_web_research_response",
    "research_part_public_evidence",
    "search_web_multi",
]
