from __future__ import annotations

import base64
from contextvars import ContextVar
from datetime import date, datetime
import hashlib
from http.client import HTTPException
import json
import math
import re
import threading
import time
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request

import httpx

from autostop_manager.bounded_http_read import TrackedTransportAdmission, urlopen as bounded_urlopen
from autostop_manager.store_change_feed_contract import (
    STORE_CHANGE_FEED_COMPATIBILITY_ENTITIES,
    STORE_CHANGE_FEED_ENTITY_TYPES,
    STORE_CHANGE_FEED_RELATED_ENTITIES,
    STORE_CHANGE_FEED_SAFE_REF_ACCESS,
    STORE_CHANGE_FEED_SOURCES,
    STORE_CHANGE_KINDS,
)


STORE_AGENT_FORMAT = "store_agent_v1"
STORE_SOURCING_ENTITY = "store_sourcing_offer"
StoreDigestSummaryMode = Literal["full", "changes_only"]
_ARMTEK_DELIVERY_DATE_FIELDS = ("estimated_delivery_at", "guaranteed_delivery_at")
_ARMTEK_TERMS_FIELDS = frozenset((*_ARMTEK_DELIVERY_DATE_FIELDS, "delivery_probability_percent"))
_ARMTEK_PERCENT_PATTERN = re.compile(r"(?:[0-9]{1,2}(?:\.[0-9]{1,6})?|100(?:\.0{1,6})?)\Z")
_SUPPLIER_RECEIVING_FIELDS = frozenset({"pickup_date", "supplier_valid_until", "sourcing_proof", "quote_delivery"})
_SUPPLIER_PROOF_PATTERN = re.compile(r"(?:rossko|berg)\.[A-Za-z0-9_-]+\.[0-9a-f]{64}")
_SUPPLIER_DEADLINE_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
STORE_ENTITIES = frozenset(
    {
        "store_part",
        "store_order",
        "store_quote_request",
        "store_batch",
        "store_warehouse_operation",
        "store_marketplace_listing",
        "store_state",
        "store_sourcing_offer",
    }
)
STORE_MANAGEMENT_OPERATIONS = frozenset(
    {
        "assign_quote_request",
        "set_quote_request_status",
        "update_quote_request_comment",
        "set_batch_storage_location",
        "mark_order_ready",
        "set_order_payment_status",
        "add_quote_request_note",
    }
)
STORE_DETAIL_LEVELS = frozenset({"summary", "full", "full_with_vin_photo"})
DEFAULT_STORE_LIMIT = 25
MAX_STORE_LIMIT = 100
MAX_CURSOR_CHARS = 4096
MAX_QUERY_CHARS = 200
MAX_FILTER_BYTES = 2000
MAX_ENTITY_ID_CHARS = 120
DEFAULT_RESPONSE_BUDGET_BYTES = 1_000_000
MAX_JSON_DEPTH = 12
MAX_JSON_CONTAINER_ITEMS = 500
MAX_QUOTE_VIN_PHOTO_PREVIEW_BYTES = 2 * 1024 * 1024

_SNAKE_CASE_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
_CORRELATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,159}$")
_ACTION_CHANGE_LIMITS = {
    "assign_quote_request": 1,
    "set_quote_request_status": 1,
    "update_quote_request_comment": 2,
    "set_batch_storage_location": 1,
    "mark_order_ready": 2,
    "set_order_payment_status": 2,
    "add_quote_request_note": 1,
}
_ENVELOPE_FIELDS = frozenset(
    {
        "ok",
        "format",
        "status",
        "summary",
        "items",
        "changes",
        "page",
        "warnings",
        "meta",
        "generated_at",
    }
)
_PAGE_FIELDS = frozenset({"has_more", "next_cursor", "replay_cursor", "limit"})
_READ_META_FIELDS = frozenset({"principal", "credential_key_id", "business_timezone", "snapshot_at"})
_ERROR_META_FIELDS = frozenset({"http_status"})
_ERROR_SUMMARY_FIELDS = frozenset({"error_code", "message", "details"})
_ERROR_DETAIL_FIELDS = frozenset(
    {
        "allowed",
        "current_generation",
        "current_updated_at",
        "issues",
        "min_available_position",
        "reset_required",
    }
)
_VALIDATION_ISSUE_FIELDS = frozenset({"location", "type", "message"})
_ENTITY_BASE_FIELDS = frozenset({"entity", "id", "entity_type", "entity_id", "updated_at", "deleted"})
_DIGEST_CHANGE_FIELDS = frozenset({"change_kind", "related_refs"})
_DIGEST_COMPACT_FIELDS = frozenset({"compact_ref", "owner_read", "safe_ref_only", "detail_access"})
_DIGEST_RELATED_REF_FIELDS = frozenset({"entity_type", "entity_id"})
_DIGEST_OWNER_READ_FIELDS = frozenset(
    {"transport", "capability_source", "source_table", "primary_key", "entity_id", "related_refs", "resolve_exact_via"}
)
_ENTITY_SUMMARY_FIELDS: dict[str, frozenset[str]] = {
    "store_part": frozenset(
        {
            "sku",
            "name",
            "manufacturer_name",
            "is_active",
            "physical_qty",
            "reserved_qty",
            "available_qty",
            "price_retail",
            "low_stock_threshold",
            "low_stock",
            "location_count",
            "data_quality_warnings",
        }
    ),
    "store_order": frozenset(
        {
            "order_number",
            "status",
            "payment_status",
            "paid_at",
            "ready_at",
            "archived_at",
            "has_archive_reason",
            "archive_reason_sha256",
            "items_count",
            "total",
            "has_external_items",
        }
    ),
    "store_quote_request": frozenset(
        {
            "request_number",
            "status",
            "assigned_user_id",
            "assigned_user_name",
            "items_count",
            "has_internal_comment",
            "internal_comment_sha256",
            "created_at",
            "archived_at",
            "has_archive_reason",
            "archive_reason_sha256",
            "notes_count",
            "agent_draft_count",
            "published_offer_count",
        }
    ),
    "store_sourcing_offer": frozenset(
        {
            "provider",
            "source_ref",
            "brand",
            "article",
            "name",
            "purchase_price",
            "proposed_sale_price",
            "available_qty",
            "availability",
            "lead_time_days",
            "price_basis",
            "fitment_confidence",
            "public_url",
            *_ARMTEK_TERMS_FIELDS,
            *_SUPPLIER_RECEIVING_FIELDS,
        }
    ),
    "store_batch": frozenset(
        {
            "part_id",
            "part_sku",
            "part_name",
            "status",
            "qty_received",
            "qty_remaining",
            "storage_location",
            "received_at",
        }
    ),
    "store_warehouse_operation": frozenset(
        {"kind", "status", "order_id", "supplier_id", "items_count", "completed_at"}
    ),
    "store_marketplace_listing": frozenset(
        {
            "marketplace",
            "account_name",
            "part_id",
            "part_sku",
            "part_name",
            "status",
            "has_error",
            "failed_export_jobs",
            "last_synced_at",
        }
    ),
    "store_state": frozenset({"status", "low_stock_threshold", "counts"}),
}
_ENTITY_FULL_FIELDS: dict[str, frozenset[str]] = {
    "store_part": frozenset(
        {
            "category_id",
            "manufacturer_id",
            "active_batch_qty",
            "locations",
            "locations_count",
            "locations_has_more",
            "nested_limit",
        }
    ),
    "store_order": frozenset({"items", "items_has_more", "nested_limit"}),
    "store_quote_request": frozenset(
        {
            "content_trust",
            "customer_name",
            "phone",
            "telegram_username",
            "email",
            "vin",
            "customer_comment",
            "delivery_method",
            "delivery_address",
            "internal_comment",
            "agreement_comment",
            "converted_order_id",
            "approved_at",
            "closed_at",
            "customer_response_draft",
            "published_customer_response",
            "customer_response_published_at",
            "customer_response_read_at",
            "has_estimate_draft",
            "items",
            "notes",
            "items_has_more",
            "nested_limit",
        }
    ),
    "store_sourcing_offer": frozenset(),
    "store_batch": frozenset({"supplier_id", "supplier_name"}),
    "store_warehouse_operation": frozenset({"items", "items_has_more", "nested_limit"}),
    "store_marketplace_listing": frozenset(
        {"has_last_error", "last_error_sha256", "error_code", "external_listing_id"}
    ),
    "store_state": frozenset({"allowed_entities"}),
}
_QUOTE_VIN_PHOTO_FIELDS = frozenset({"sha256", "content_type", "byte_size", "width", "height"})
_STORE_STATE_COUNT_FIELDS = frozenset(
    {
        "parts",
        "active_orders",
        "open_quote_requests",
        "failed_marketplace_listings",
        "failed_marketplace_export_jobs",
    }
)
_PART_LOCATION_FIELDS = frozenset(
    {
        "storage_location",
        "physical_qty",
        "reserved_qty",
        "available_qty",
        "batch_ids",
        "batch_ids_count",
        "batch_ids_has_more",
    }
)
_ORDER_ITEM_FIELDS = frozenset({"item_id", "source", "part_id", "sku", "name", "qty", "local_stock"})
_LOCAL_STOCK_FIELDS = frozenset({"physical_qty", "reserved_qty", "available_qty"})
_QUOTE_ITEM_FIELDS = frozenset({"item_id", "part_description", "quantity", "comment", "sort_order", "offers"})
_QUOTE_OFFER_FIELDS = frozenset(
    {
        "offer_id",
        "publication_status",
        "origin",
        "candidate_key",
        "part_name",
        "part_sku",
        "brand",
        "supplier",
        "purchase_price",
        "sale_price",
        "delivery_days",
        "comment",
        "is_selected",
        "source_kind",
        "source_ref",
        "source_url",
        "availability",
        "price_basis",
        "fitment_confidence",
        "oem_reference",
        "is_recommended",
        "created_at",
        "updated_at",
    }
)
_QUOTE_NOTE_FIELDS = frozenset({"note_id", "text", "origin", "author_display_name", "created_at"})
_WAREHOUSE_ITEM_FIELDS = frozenset({"item_id", "part_id", "part_sku", "part_name", "qty", "storage_location"})
_RUNTIME_SUMMARY_FIELDS = frozenset(
    {
        "service",
        "status",
        "api_version",
        "format",
        "read_contract",
        "cursor_version",
        "cursor_versions",
        "max_page_limit",
        "change_feed",
        "state",
        "features",
    }
)
_CURSOR_VERSION_FIELDS = frozenset({"digest", "search", "legacy_timestamp"})
_CHANGE_FEED_FIELDS = frozenset(
    {
        "generation",
        "current_sequence",
        "min_available_position",
        "event_count",
        "oldest_changed_at",
        "newest_changed_at",
        "retention_mode",
        "payload_contract",
        "tracked_table_count",
        "privacy_or_infrastructure_exempt_table_count",
        "entity_type_count",
    }
)
_RUNTIME_FEATURE_FIELDS = frozenset(
    {
        "quote_full_read_enabled",
        "quote_draft_write_enabled",
        "supplier_lookup_enabled",
        "rossko_configured",
    }
)
_DIGEST_SUMMARY_FIELDS = frozenset(
    {
        "snapshot_at",
        "business_timezone",
        "checkpoint_cursor",
        "changes_count",
        "changed_orders_count",
        "changed_quote_requests_count",
        "changed_quote_requests",
        "changed_orders",
        "order_status_distribution",
        "inventory",
        "latest_receipts",
        "latest_shipments",
        "marketplace_errors",
        "baseline",
    }
)
_STATUS_DISTRIBUTION_FIELDS = frozenset({"status", "count"})
_INVENTORY_FIELDS = frozenset(
    {
        "position_count",
        "physical_qty",
        "reserved_qty",
        "available_qty",
        "purchase_stock_value",
        "retail_stock_value",
        "low_stock_threshold",
        "low_stock_count",
        "low_stock_items",
    }
)
_LOW_STOCK_ITEM_FIELDS = frozenset({"entity_id", "sku", "name", "physical_qty", "reserved_qty", "available_qty"})
_COMPACT_OPERATION_FIELDS = frozenset(
    {
        "entity_id",
        "kind",
        "status",
        "order_id",
        "supplier_id",
        "items_count",
        "created_at",
        "completed_at",
    }
)
_MARKETPLACE_ERRORS_FIELDS = frozenset({"failed_listings", "failed_export_jobs", "latest", "retention"})
_MARKETPLACE_EXPORT_RETENTION_FIELDS = frozenset({"enabled", "full_history_hours", "counts_scope"})
_MARKETPLACE_ERROR_ITEM_FIELDS = frozenset(
    {
        "job_id",
        "part_id",
        "account_id",
        "error_code",
        "has_error_message",
        "error_message_sha256",
        "created_at",
    }
)
_BOOTSTRAP_SUMMARY_FIELDS = frozenset(
    {
        "store_api_ready",
        "product_count",
        "active_order_count",
        "open_quote_request_count",
        "inventory",
        "marketplaces",
        "contract_version",
        "bootstrap_snapshot_version",
    }
)
_BOOTSTRAP_MARKETPLACES_FIELDS = frozenset(
    {
        "accounts_total",
        "active_accounts",
        "listing_status",
        "export_job_status",
        "export_errors",
    }
)
_BOOTSTRAP_LISTING_STATUS_FIELDS = frozenset({"draft", "published", "failed", "archived"})
_BOOTSTRAP_EXPORT_STATUS_FIELDS = frozenset({"pending", "sent", "failed"})
_BOOTSTRAP_ERROR_REPORT_FIELDS = frozenset({"counts", "latest", "retention"})
_BOOTSTRAP_ERROR_COUNT_FIELDS = frozenset({"last_24_hours", "last_7_days", "all_time"})
_BOOTSTRAP_ERROR_ITEM_FIELDS = frozenset({"error_at", "error_code", "part_id", "account_id", "attempt_count"})
_CHANGED_ORDER_FIELDS = frozenset({"entity_id", "order_number", "status", "items"})
_CHANGED_ORDER_ITEM_FIELDS = frozenset({"item_id", "source", "part_id", "sku", "name", "qty"})
_SEARCH_SUMMARY_FIELDS = frozenset({"entity", "matches"})
_ARMTEK_SEARCH_STATUSES = frozenset(
    {"returned", "no_offers", "partial", "disabled", "invalid_query", "skipped_by_limit", "truncated", "unavailable"}
)
_ENTITY_CONTEXT_SUMMARY_FIELDS = frozenset({"entity", "entity_id", "detail"})
_ACTION_SUMMARY_FIELDS = frozenset({"operation", "mode", "target_id", "changed", "result"})
_ACTION_CHANGE_FIELDS = frozenset({"field", "before", "after"})
_ACTION_ALLOWED_CHANGE_NAMES = {
    "assign_quote_request": frozenset({"assigned_user_id"}),
    "set_quote_request_status": frozenset({"status"}),
    "update_quote_request_comment": frozenset({"has_internal_comment", "internal_comment_sha256"}),
    "add_quote_request_note": frozenset({"notes_count"}),
    "set_batch_storage_location": frozenset({"storage_location"}),
    "mark_order_ready": frozenset({"status", "ready_at"}),
    "set_order_payment_status": frozenset({"payment_status", "paid_at"}),
}
_ACTION_META_FIELDS = frozenset(
    {
        "correlation_id",
        "idempotency_key",
        "idempotency_replay",
        "owner_intent_present",
        "owner_intent_sha256",
        "effects",
        "external_effect_state",
        "dry_run_proof_ttl_seconds",
        "external_effect_manual_reconciliation_required",
        "external_effect_reconciliation_reason",
        "external_effect_reconciled_at",
    }
)
_ACTION_RESULT_FIELDS: dict[str, frozenset[str]] = {
    "assign_quote_request": frozenset(
        {
            "entity_type",
            "entity_id",
            "request_number",
            "status",
            "assigned_user_id",
            "has_internal_comment",
            "internal_comment_sha256",
            "notes_count",
            "agent_draft_count",
            "published_offer_count",
            "updated_at",
        }
    ),
    "set_quote_request_status": frozenset(
        {
            "entity_type",
            "entity_id",
            "request_number",
            "status",
            "assigned_user_id",
            "has_internal_comment",
            "internal_comment_sha256",
            "notes_count",
            "agent_draft_count",
            "published_offer_count",
            "updated_at",
        }
    ),
    "update_quote_request_comment": frozenset(
        {
            "entity_type",
            "entity_id",
            "request_number",
            "status",
            "assigned_user_id",
            "has_internal_comment",
            "internal_comment_sha256",
            "notes_count",
            "agent_draft_count",
            "published_offer_count",
            "updated_at",
        }
    ),
    "add_quote_request_note": frozenset(
        {
            "entity_type",
            "entity_id",
            "request_number",
            "status",
            "assigned_user_id",
            "has_internal_comment",
            "internal_comment_sha256",
            "notes_count",
            "agent_draft_count",
            "published_offer_count",
            "updated_at",
        }
    ),
    "set_batch_storage_location": frozenset({"entity_type", "entity_id", "part_id", "storage_location", "updated_at"}),
    "mark_order_ready": frozenset(
        {"entity_type", "entity_id", "order_number", "status", "payment_status", "paid_at", "ready_at", "updated_at"}
    ),
    "set_order_payment_status": frozenset(
        {"entity_type", "entity_id", "order_number", "status", "payment_status", "paid_at", "ready_at", "updated_at"}
    ),
}
_ACTION_EFFECT_FIELDS: dict[str, frozenset[str]] = {
    "append_internal_note": frozenset({"effect", "text_sha256"}),
    "customer_notification": frozenset({"effect", "applies"}),
    "quote_status_change": frozenset({"effect", "applies"}),
    "set_order_status": frozenset({"effect", "status"}),
    "set_ready_at": frozenset({"effect"}),
    "sync_shipment_draft": frozenset({"effect", "applies", "local_items"}),
    "create_internal_order_ready_notification": frozenset({"effect", "applies"}),
    "attempt_external_customer_notifier_after_commit": frozenset(
        {
            "effect",
            "applies",
            "best_effort",
            "configured",
            "customer_linked",
            "cached_chat_available",
            "deliverability",
        }
    ),
}
_SOURCING_WARNING_VALUES = frozenset(
    {
        "sourcing_provider_deadline_exceeded",
        "sourcing_provider_capacity_exhausted",
        "sourcing_provider_unavailable",
        "armtek_stock_quantity_unverified",
        "armtek_provider_warning",
        "armtek_rate_limited",
    }
)
_ACTIVE_QUOTE_OFFERS_WARNING = "quote_active_offers_truncated"
_WARNING_VALUES = _SOURCING_WARNING_VALUES | frozenset(
    {
        "since_replayed_from_change_feed_origin_for_no_skip",
        "external_notifier_is_best_effort",
        "dry_run_proof_expires_in_30_minutes",
        "external_notifier_delivery_outcome_uncertain_manual_reconciliation_required",
    }
)
_ALWAYS_REDACT_KEYS = {
    "access_token",
    "api_key",
    "authorization",
    "manage_token",
    "password",
    "read_token",
    "refresh_token",
    "secret",
    "token",
}
_CONTACT_REDACT_KEYS = {
    "address",
    "buyer",
    "buyer_name",
    "client",
    "client_email",
    "client_name",
    "client_phone",
    "customer_email",
    "customer_name",
    "customer_phone",
    "contact",
    "contacts",
    "customer",
    "delivery_address",
    "email",
    "full_name",
    "phone",
    "phone_number",
    "recipient",
    "recipient_name",
}
_IDENTIFIER_REDACT_KEYS = {"license_plate", "vin"}


# Separate from public-provider capacity: two Store readers and one stateful worker.
_STORE_TRANSPORT_ADMISSIONS = threading.BoundedSemaphore(3)
_STORE_SOURCING_TRANSPORT_ADMISSIONS = TrackedTransportAdmission(1)
store_transport_admission: ContextVar[TrackedTransportAdmission | None] = ContextVar(
    "store_transport_admission", default=None
)
_RESPONSE_BUDGET = ContextVar("store_response_budget", default=DEFAULT_RESPONSE_BUDGET_BYTES)
_ERROR_RESPONSE_BUDGET = ContextVar("store_error_response_budget", default=DEFAULT_RESPONSE_BUDGET_BYTES)
_HTTP_DEADLINE: ContextVar[float | None] = ContextVar("store_http_deadline", default=None)


def urlopen(request: Request, *, timeout: float):
    """Keep the HTTP test seam while bounding the complete stream and worker count."""

    try:
        return bounded_urlopen(
            request,
            timeout=timeout,
            maximum=_RESPONSE_BUDGET.get() + 1,
            truncate=True,
            error_maximum=_ERROR_RESPONSE_BUDGET.get(),
            admission=store_transport_admission.get() or _STORE_TRANSPORT_ADMISSIONS,
            deadline=_HTTP_DEADLINE.get(),
            preserve_error_status=True,
        )
    except httpx.InvalidURL as exc:
        raise URLError("provider_request_invalid") from exc


def _open_response(
    request: Request, *, timeout: float, deadline: float, maximum: int, error_maximum: int, sourcing: bool = False
):
    budget_token = _RESPONSE_BUDGET.set(maximum)
    error_budget_token = _ERROR_RESPONSE_BUDGET.set(error_maximum)
    deadline_token = _HTTP_DEADLINE.set(deadline)
    transport_token = (
        store_transport_admission.set(_STORE_SOURCING_TRANSPORT_ADMISSIONS)
        if sourcing and store_transport_admission.get() is None
        else None
    )
    try:
        return urlopen(request, timeout=timeout)
    finally:
        if transport_token is not None:
            store_transport_admission.reset(transport_token)
        _HTTP_DEADLINE.reset(deadline_token)
        _ERROR_RESPONSE_BUDGET.reset(error_budget_token)
        _RESPONSE_BUDGET.reset(budget_token)


def _pre_dispatch_error(error: URLError) -> str | None:
    return {
        "provider_transport_busy": "store_transport_busy",
        "provider_transport_unavailable": "store_transport_unavailable",
        "provider_request_invalid": "store_request_invalid",
    }.get(str(error.reason))


def clamp_store_limit(limit: int, *, default: int = DEFAULT_STORE_LIMIT) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, MAX_STORE_LIMIT))


class _StoreCircuit:
    def __init__(self) -> None:
        self._failure_count = 0
        self._opened_at: float | None = None
        self._lock = threading.Lock()

    def status(self, cooldown_seconds: float) -> tuple[bool, int]:
        with self._lock:
            if self._opened_at is None:
                return False, self._failure_count
            if time.monotonic() - self._opened_at < cooldown_seconds:
                return True, self._failure_count
            self._opened_at = None
            self._failure_count = 0
            return False, 0

    def record_success(self) -> None:
        with self._lock:
            self._failure_count = 0
            self._opened_at = None

    def record_failure(self, threshold: int) -> None:
        with self._lock:
            self._failure_count += 1
            if self._failure_count >= threshold:
                self._opened_at = time.monotonic()


class StoreApiClient:
    """Bounded internal AutoStop App client with runtime-injected credentials.

    The client intentionally has no filesystem, database, or environment access.
    Configuration is injected by the Manager composition root.
    """

    def __init__(
        self,
        *,
        api_url: str,
        read_token: str,
        manage_token: str,
        quote_token: str = "",
        timeout: float = 8.0,
        max_read_attempts: int = 2,
        max_response_bytes: int = DEFAULT_RESPONSE_BUDGET_BYTES,
        failure_threshold: int = 3,
        circuit_cooldown_seconds: float = 30.0,
    ) -> None:
        self.api_url = str(api_url or "").strip().rstrip("/")
        self._read_token = str(read_token or "").strip()
        self._manage_token = str(manage_token or "").strip()
        self._quote_token = str(quote_token or "").strip()
        configured_timeout = float(timeout)
        if not math.isfinite(configured_timeout):
            raise ValueError("store timeout must be finite")
        self.timeout = max(0.1, configured_timeout)
        self.max_read_attempts = max(1, min(int(max_read_attempts), 3))
        self.max_response_bytes = max(1024, int(max_response_bytes))
        self.failure_threshold = max(1, int(failure_threshold))
        self.circuit_cooldown_seconds = max(0.0, float(circuit_cooldown_seconds))
        self._circuit = _StoreCircuit()
        self._sourcing_circuit = _StoreCircuit()

    def __repr__(self) -> str:
        return (
            "StoreApiClient("
            f"configured={bool(self.api_url and self._read_token)}, "
            f"manage_configured={bool(self.api_url and self._manage_token)}, "
            f"quote_configured={bool(self.api_url and self._quote_token)}, "
            f"timeout={self.timeout!r})"
        )

    def runtime_status(self, *, live: bool = False) -> dict[str, Any]:
        local = self.local_status()
        if not live:
            return {
                "ok": local["read_configured"],
                "format": STORE_AGENT_FORMAT,
                "status": "ready" if local["read_configured"] and not local["circuit_open"] else "degraded",
                "summary": local,
                "items": [],
                "page": {},
                "warnings": [] if local["read_configured"] else ["store_read_not_configured"],
                "meta": {"source": "autostop_store_adapter", "live_check": False},
            }
        result = self._request(
            "GET",
            "/runtime-status",
            expected_item_limit=1,
            expected_change_limit=0,
            response_contract="runtime",
        )
        summary = result.get("summary")
        if isinstance(summary, dict):
            result["summary"] = {**summary, "adapter": self.local_status()}
        meta = result.get("meta")
        if isinstance(meta, dict):
            meta["live_check"] = True
        return result

    def bootstrap_snapshot(self) -> dict[str, Any]:
        return self._request(
            "GET",
            "/bootstrap-snapshot",
            expected_item_limit=0,
            expected_change_limit=0,
            response_contract="bootstrap_snapshot",
        )

    def local_status(self) -> dict[str, Any]:
        circuit_open, failure_count = self._circuit.status(self.circuit_cooldown_seconds)
        return {
            "read_configured": bool(self.api_url and self._read_token),
            "manage_configured": bool(self.api_url and self._manage_token),
            "quote_configured": bool(self.api_url and self._quote_token),
            "circuit_open": circuit_open,
            "consecutive_failures": failure_count,
        }

    def digest(
        self,
        *,
        baseline: bool = False,
        since: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_STORE_LIMIT,
        summary_mode: StoreDigestSummaryMode = "full",
    ) -> dict[str, Any]:
        if summary_mode not in ("full", "changes_only"):
            return self._error("invalid_store_digest_summary_mode", attempt_count=0, status="blocked")
        page_limit = clamp_store_limit(limit)
        query: dict[str, Any] = {"baseline": "true" if baseline else "false", "limit": page_limit}
        if since:
            query["since"] = str(since)
        if cursor:
            query["cursor"] = self._validate_cursor(cursor)
        if summary_mode == "changes_only":
            query["summary_mode"] = summary_mode
        return self._request(
            "GET",
            "/digest",
            query=query,
            expected_item_limit=page_limit,
            expected_change_limit=page_limit,
            response_contract="digest",
        )

    def search(
        self,
        *,
        entity: str,
        query_text: str = "",
        filters: dict[str, Any] | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_STORE_LIMIT,
    ) -> dict[str, Any]:
        normalized_entity = self._validate_entity(entity)
        page_limit = clamp_store_limit(limit)
        normalized_query = str(query_text or "").strip()
        if len(normalized_query) > MAX_QUERY_CHARS:
            raise ValueError("store search query is too large")
        query: dict[str, Any] = {
            "entity": normalized_entity,
            "query": normalized_query,
            "limit": page_limit,
        }
        if filters is not None:
            if not isinstance(filters, dict):
                raise ValueError("store search filters must be an object")
            encoded_filters = json.dumps(filters, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if len(encoded_filters.encode("utf-8")) > MAX_FILTER_BYTES:
                raise ValueError("store search filters are too large")
            if filters:
                query["filters"] = encoded_filters
        if cursor:
            query["cursor"] = self._validate_cursor(cursor)
        return self._request(
            "GET",
            "/search",
            query=query,
            expected_item_limit=page_limit,
            expected_change_limit=0,
            response_contract="search",
            expected_entity=normalized_entity,
            quote_access=normalized_entity == STORE_SOURCING_ENTITY,
        )

    def entity_context(
        self,
        *,
        entity: str,
        entity_id: str,
        detail: str = "summary",
    ) -> dict[str, Any]:
        normalized_entity = self._validate_entity(entity)
        if normalized_entity == STORE_SOURCING_ENTITY:
            raise ValueError("store_sourcing_offer is lookup-only")
        normalized_id = str(entity_id or "").strip()
        if not normalized_id:
            raise ValueError("entity_id is required")
        if len(normalized_id) > MAX_ENTITY_ID_CHARS:
            raise ValueError("entity_id is too large")
        normalized_detail = str(detail or "summary").strip().casefold()
        if normalized_detail not in STORE_DETAIL_LEVELS:
            raise ValueError("unsupported store detail level")
        if normalized_detail == "full_with_vin_photo" and normalized_entity != "store_quote_request":
            raise ValueError("full_with_vin_photo is available only for store_quote_request")
        full_quote = normalized_entity == "store_quote_request" and normalized_detail in {"full", "full_with_vin_photo"}
        query = {"detail": normalized_detail}
        if full_quote:
            query["quote_offers"] = "active"
        path = f"/entities/{quote(normalized_entity, safe='')}/{quote(normalized_id, safe='')}"
        return self._request(
            "GET",
            path,
            query=query,
            expected_item_limit=1,
            expected_change_limit=0,
            response_contract="entity",
            expected_entity=normalized_entity,
            expected_detail=normalized_detail,
            quote_access=full_quote,
        )

    def quote_vin_photo_preview(
        self,
        *,
        quote_request_id: str,
        expected_photo_sha256: str,
    ) -> dict[str, Any]:
        normalized_id = str(quote_request_id or "").strip()
        if not normalized_id:
            raise ValueError("quote_request_id is required")
        if len(normalized_id) > MAX_ENTITY_ID_CHARS:
            raise ValueError("quote_request_id is too large")
        normalized_sha256 = str(expected_photo_sha256 or "").strip().casefold()
        if re.fullmatch(r"[a-f0-9]{64}", normalized_sha256) is None:
            raise ValueError("expected_photo_sha256 must be a lowercase SHA-256 value")
        if not self.api_url:
            return self._error("store_api_url_missing", attempt_count=0)
        if not self._quote_token:
            return self._error("store_quote_token_missing", attempt_count=0)
        if self._circuit.status(self.circuit_cooldown_seconds)[0]:
            return self._error("store_circuit_open", attempt_count=0)

        deadline = time.monotonic() + self.timeout
        path = (
            f"/entities/store_quote_request/{quote(normalized_id, safe='')}/vin-photo-preview"
            f"?{urlencode({'expected_sha256': normalized_sha256})}"
        )
        url = f"{self.api_url}{path}"
        headers = {
            "Accept": "image/jpeg",
            "Authorization": f"Bearer {self._quote_token}",
            "User-Agent": "AutostopManager/0.1",
        }
        attempt_count = 0
        last_error = "store_attachment_timeout_or_network_error"
        http_status: int | None = None
        for attempt in range(1, self.max_read_attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt_count = attempt
            try:
                request = Request(url, headers=headers, method="GET")
                with _open_response(
                    request,
                    timeout=remaining,
                    deadline=deadline,
                    maximum=MAX_QUOTE_VIN_PHOTO_PREVIEW_BYTES,
                    error_maximum=self.max_response_bytes,
                ) as response:
                    content_type = (
                        str(getattr(response, "headers", {}).get("Content-Type", ""))
                        .split(";", 1)[0]
                        .strip()
                        .casefold()
                    )
                    content = response.read(MAX_QUOTE_VIN_PHOTO_PREVIEW_BYTES + 1)
                if content_type != "image/jpeg":
                    raise ValueError("store_attachment_content_type_invalid")
                if not content or len(content) > MAX_QUOTE_VIN_PHOTO_PREVIEW_BYTES:
                    raise ValueError("store_attachment_response_too_large")
                actual_sha256 = hashlib.sha256(content).hexdigest()
                self._circuit.record_success()
                return {
                    "ok": True,
                    "format": STORE_AGENT_FORMAT,
                    "status": "completed",
                    "summary": {
                        "entity": "store_quote_request",
                        "entity_id": normalized_id,
                        "attachment": {
                            "sha256": normalized_sha256,
                            "content_type": content_type,
                            "byte_size": len(content),
                            "preview_sha256": actual_sha256,
                        },
                    },
                    "data": {
                        "content_base64": base64.b64encode(content).decode("ascii"),
                        "content_type": content_type,
                    },
                    "warnings": [],
                    "meta": {
                        "source": "autostop_store_api",
                        "attempt_count": attempt,
                        "request_dispatched": True,
                        "outcome_uncertain": False,
                    },
                }
            except HTTPError as exc:
                http_status = int(exc.code)
                exc.close()
                if 500 <= http_status < 600:
                    last_error = f"store_attachment_http_{http_status}"
                    continue
                code = "store_attachment_not_found" if http_status == 404 else "store_attachment_request_rejected"
                if http_status == 409:
                    code = "store_attachment_stale"
                self._circuit.record_success()
                return self._error(
                    code,
                    attempt_count=attempt,
                    status="conflict" if http_status == 409 else "blocked",
                    request_dispatched=True,
                    outcome_uncertain=False,
                    http_status=http_status,
                )
            except URLError as exc:
                dispatch_error = _pre_dispatch_error(exc)
                if dispatch_error:
                    return self._error(
                        dispatch_error,
                        attempt_count=attempt - 1,
                        request_dispatched=attempt > 1,
                        outcome_uncertain=False,
                    )
                last_error = "store_attachment_timeout_or_network_error"
            except (OSError, HTTPException):
                last_error = "store_attachment_timeout_or_network_error"
            except (TypeError, ValueError):
                self._circuit.record_failure(self.failure_threshold)
                return self._error(
                    "store_attachment_response_invalid",
                    attempt_count=attempt,
                    request_dispatched=True,
                    outcome_uncertain=False,
                )
        self._circuit.record_failure(self.failure_threshold)
        return self._error(
            last_error,
            attempt_count=attempt_count,
            request_dispatched=bool(attempt_count),
            outcome_uncertain=False,
            http_status=http_status,
        )

    def management_action(
        self,
        *,
        operation: str,
        target_id: str,
        expected_updated_at: str,
        owner_intent: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        planned_changes: dict[str, Any],
    ) -> dict[str, Any]:
        normalized_operation = str(operation or "").strip().casefold()
        if normalized_operation not in STORE_MANAGEMENT_OPERATIONS:
            raise ValueError("unsupported store management operation")
        normalized_mode = str(mode or "").strip().casefold()
        if normalized_mode not in {"dry_run", "apply"}:
            raise ValueError("mode must be dry_run or apply")
        normalized_correlation_id = str(correlation_id or "").strip()
        if _CORRELATION_ID.fullmatch(normalized_correlation_id) is None:
            raise ValueError("correlation_id has an invalid format")
        body = {
            "target_id": str(target_id or "").strip(),
            "expected_updated_at": str(expected_updated_at or "").strip(),
            "owner_intent": str(owner_intent or "").strip(),
            "idempotency_key": str(idempotency_key or "").strip(),
            "correlation_id": normalized_correlation_id,
            "mode": normalized_mode,
            "planned_changes": dict(planned_changes or {}),
        }
        return self._request(
            "POST",
            f"/actions/{quote(normalized_operation, safe='')}",
            json_body=body,
            manage=True,
            expected_item_limit=0,
            expected_change_limit=_ACTION_CHANGE_LIMITS[normalized_operation],
            response_contract="action",
            expected_operation=normalized_operation,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        manage: bool = False,
        expected_item_limit: int,
        expected_change_limit: int,
        response_contract: str,
        expected_entity: str | None = None,
        expected_detail: str | None = None,
        expected_operation: str | None = None,
        quote_access: bool = False,
    ) -> dict[str, Any]:
        if not self.api_url:
            return self._error("store_api_url_missing", attempt_count=0)
        token = self._manage_token if manage else (self._quote_token if quote_access else self._read_token)
        if not token:
            error_code = (
                "store_manage_token_missing"
                if manage
                else ("store_quote_token_missing" if quote_access else "store_read_token_missing")
            )
            return self._error(error_code, attempt_count=0)
        sourcing = method == "GET" and path == "/search" and expected_entity == STORE_SOURCING_ENTITY
        circuit = self._sourcing_circuit if sourcing else self._circuit
        if circuit.status(self.circuit_cooldown_seconds)[0]:
            return self._error("store_circuit_open", attempt_count=0)

        deadline = time.monotonic() + self.timeout
        try:
            url = f"{self.api_url}{path}"
            if query:
                url = f"{url}?{urlencode(query)}"
            data = None
            headers = {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "AutostopManager/0.1",
            }
            headers.update(
                {"X-Store-Export-Retention": "1"} if response_contract in {"digest", "bootstrap_snapshot"} else {}
            )
            if json_body is not None:
                data = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                headers["Content-Type"] = "application/json"
            request = Request(url, data=data, headers=headers, method=method)
        except (TypeError, UnicodeError, ValueError):
            return self._error("store_request_invalid", attempt_count=0)

        attempts = self.max_read_attempts if method == "GET" else 1
        last_error = "store_timeout_or_network_error"
        attempt_count = 0
        http_status: int | None = None
        request_dispatched = False
        for attempt in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt_count = attempt
            request_dispatched = True
            try:
                with _open_response(
                    request,
                    timeout=remaining,
                    deadline=deadline,
                    maximum=self.max_response_bytes,
                    error_maximum=self.max_response_bytes,
                    sourcing=sourcing,
                ) as response:
                    raw = response.read(self.max_response_bytes + 1)
                if len(raw) > self.max_response_bytes:
                    last_error = "store_response_too_large"
                    break
                payload = json.loads(raw.decode("utf-8"))
                self._validate_envelope(
                    payload,
                    expected_item_limit=expected_item_limit,
                    expected_change_limit=expected_change_limit,
                    response_contract=response_contract,
                    expected_entity=expected_entity,
                    expected_detail=expected_detail,
                    expected_operation=expected_operation,
                )
                _validate_action_binding(payload, response_contract=response_contract, request_body=json_body)
                circuit.record_success()
                redacted = _redact_payload(payload, allow_quote_pii=quote_access)
                meta = redacted.setdefault("meta", {})
                if isinstance(meta, dict):
                    meta.update(
                        {
                            "source": "autostop_store_api",
                            "attempt_count": attempt,
                            "request_dispatched": True,
                            "outcome_uncertain": False,
                        }
                    )
                return redacted
            except HTTPError as exc:
                status_code = int(exc.code)
                http_status = status_code
                last_error = f"store_http_{status_code}"
                if 300 <= status_code < 400:
                    exc.close()
                    last_error = "store_redirect_rejected"
                    break
                rejection = self._terminal_http_rejection(
                    exc,
                    expected_item_limit=expected_item_limit,
                    expected_change_limit=expected_change_limit,
                    attempt_count=attempt,
                    response_contract=response_contract,
                    expected_entity=expected_entity,
                    expected_detail=expected_detail,
                    expected_operation=expected_operation,
                    sourcing=sourcing,
                )
                if rejection is not None:
                    circuit.record_success()
                    return rejection
            except URLError as exc:
                dispatch_error = _pre_dispatch_error(exc)
                if dispatch_error:
                    return self._error(
                        dispatch_error,
                        attempt_count=attempt - 1,
                        request_dispatched=attempt > 1,
                        outcome_uncertain=False,
                    )
                last_error = "store_timeout_or_network_error"
            except (OSError, HTTPException):
                last_error = "store_timeout_or_network_error"
            except UnicodeDecodeError:
                last_error = "store_response_encoding_invalid"
                break
            except json.JSONDecodeError:
                last_error = "store_response_json_invalid"
                break
            except (RecursionError, TypeError, ValueError):
                last_error = "store_response_schema_invalid"
                break

        circuit.record_failure(self.failure_threshold)
        return self._error(
            last_error,
            attempt_count=attempt_count,
            request_dispatched=request_dispatched,
            outcome_uncertain=method == "POST" and request_dispatched,
            http_status=http_status,
        )

    def _terminal_http_rejection(
        self,
        error: HTTPError,
        *,
        expected_item_limit: int,
        expected_change_limit: int,
        attempt_count: int,
        response_contract: str,
        expected_entity: str | None,
        expected_detail: str | None,
        expected_operation: str | None,
        sourcing: bool,
    ) -> dict[str, Any] | None:
        status_code = int(error.code)
        client_rejection = 400 <= status_code < 500
        if not client_rejection and not (sourcing and status_code == 503):
            error.close()
            return None
        fallback = (
            self._error(
                f"store_http_{status_code}",
                attempt_count=attempt_count,
                status="conflict" if status_code == 409 else "blocked",
                request_dispatched=True,
                http_status=status_code,
            )
            if client_rejection
            else None
        )
        try:
            with error:
                raw = error.read(self.max_response_bytes + 1)
            if len(raw) > self.max_response_bytes:
                return fallback
            payload = json.loads(raw.decode("utf-8"))
            self._validate_envelope(
                payload,
                expected_item_limit=expected_item_limit,
                expected_change_limit=expected_change_limit,
                response_contract=response_contract,
                expected_entity=expected_entity,
                expected_detail=expected_detail,
                expected_operation=expected_operation,
            )
        except (OSError, HTTPException, RecursionError, TypeError, ValueError):
            return fallback
        # Store uses 503 for a disabled suppliers feature as well as genuine
        # outages. Only the typed rejection of this lookup is terminal.
        if not client_rejection and (
            payload["ok"]
            or payload["status"] != "blocked"
            or payload["summary"].get("error_code") != "AGENT_FEATURE_DISABLED"
        ):
            return None
        if payload["ok"]:
            return self._error(
                "store_response_schema_invalid",
                attempt_count=attempt_count,
                request_dispatched=True,
                outcome_uncertain=response_contract == "action",
                http_status=status_code,
            )
        redacted = _redact_payload(payload)
        meta = redacted.setdefault("meta", {})
        if isinstance(meta, dict):
            meta.update(
                {
                    "source": "autostop_store_api",
                    "attempt_count": attempt_count,
                    "http_status": status_code,
                    "request_dispatched": True,
                    "outcome_uncertain": False,
                }
            )
        return redacted

    def _validate_envelope(
        self,
        payload: Any,
        *,
        expected_item_limit: int,
        expected_change_limit: int,
        response_contract: str,
        expected_entity: str | None,
        expected_detail: str | None,
        expected_operation: str | None,
    ) -> None:
        if not isinstance(payload, dict):
            raise ValueError("store response must be an object")
        if payload.get("format") != STORE_AGENT_FORMAT:
            raise ValueError("unexpected store response format")
        if not isinstance(payload.get("ok"), bool):
            raise ValueError("store response ok must be boolean")
        if not isinstance(payload.get("status"), str):
            raise ValueError("store response status must be a string")
        _validate_snake_case_keys(payload)
        _require_allowed_keys(payload, _ENVELOPE_FIELDS, path="<root>")
        for object_key in ("summary", "page", "meta"):
            if not isinstance(payload.get(object_key), dict):
                raise ValueError(f"{object_key} must be an object")
        warnings = payload.get("warnings")
        if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
            raise ValueError("warnings must be a string list")
        collection_limits = {
            "items": expected_item_limit,
            "changes": expected_change_limit,
        }
        for collection_key, collection_limit in collection_limits.items():
            collection = payload.get(collection_key, [])
            if not isinstance(collection, list):
                raise ValueError(f"{collection_key} must be a list")
            if len(collection) > collection_limit:
                raise ValueError(f"{collection_key} exceeds the bounded limit")
            if any(not isinstance(item, dict) for item in collection):
                raise ValueError(f"{collection_key} must contain objects")
        page = payload["page"]
        _require_allowed_keys(page, _PAGE_FIELDS, path="page")
        if page:
            if "has_more" in page and not isinstance(page["has_more"], bool):
                raise ValueError("page.has_more must be boolean")
            next_cursor = page.get("next_cursor")
            if next_cursor is not None and not isinstance(next_cursor, str):
                raise ValueError("page.next_cursor must be a string or null")
            if isinstance(next_cursor, str) and len(next_cursor) > MAX_CURSOR_CHARS:
                raise ValueError("page.next_cursor is too large")
            if page.get("has_more") is True and not next_cursor:
                raise ValueError("page.next_cursor is required when has_more is true")
            replay_cursor = page.get("replay_cursor")
            if replay_cursor is not None and not isinstance(replay_cursor, str):
                raise ValueError("page.replay_cursor must be a string or null")
            if isinstance(replay_cursor, str) and len(replay_cursor) > MAX_CURSOR_CHARS:
                raise ValueError("page.replay_cursor is too large")
        _validate_contract_payload(
            payload,
            response_contract=response_contract,
            expected_entity=expected_entity,
            expected_detail=expected_detail,
            expected_operation=expected_operation,
        )

    def _validate_entity(self, entity: str) -> str:
        normalized = str(entity or "").strip().casefold()
        if normalized not in STORE_ENTITIES:
            raise ValueError("unsupported store entity")
        return normalized

    def _validate_cursor(self, cursor: str) -> str:
        normalized = str(cursor or "").strip()
        if not normalized:
            raise ValueError("cursor cannot be empty")
        if len(normalized) > MAX_CURSOR_CHARS:
            raise ValueError("cursor is too large")
        return normalized

    def _error(
        self,
        code: str,
        *,
        attempt_count: int,
        status: str = "degraded",
        request_dispatched: bool = False,
        outcome_uncertain: bool = False,
        http_status: int | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "source": "autostop_store_adapter",
            "attempt_count": int(attempt_count),
            "read_configured": bool(self.api_url and self._read_token),
            "manage_configured": bool(self.api_url and self._manage_token),
            "request_dispatched": bool(request_dispatched),
            "outcome_uncertain": bool(outcome_uncertain),
        }
        if http_status is not None:
            meta["http_status"] = int(http_status)
        return {
            "ok": False,
            "format": STORE_AGENT_FORMAT,
            "status": status,
            "summary": {"error_code": str(code)},
            "items": [],
            "changes": [],
            "page": {},
            "warnings": [str(code)],
            "meta": meta,
        }


def _require_allowed_keys(value: Any, allowed: frozenset[str], *, path: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be an object")
    unknown = sorted(str(key) for key in value if str(key) not in allowed)
    if unknown:
        raise ValueError(f"unknown Store field at {path}: {unknown[0]}")


def _require_object_list(value: Any, *, path: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{path} must be an object list")
    return value


def _validate_entity_items(item: dict[str, Any], *, entity: str, path: str) -> None:
    nested_fields = {
        "store_order": _ORDER_ITEM_FIELDS,
        "store_quote_request": _QUOTE_ITEM_FIELDS,
        "store_warehouse_operation": _WAREHOUSE_ITEM_FIELDS,
    }.get(entity)
    if nested_fields is None:
        raise ValueError(f"{path}.items is not allowed for {entity}")
    for index, nested in enumerate(_require_object_list(item["items"], path=f"{path}.items")):
        nested_path = f"{path}.items[{index}]"
        _require_allowed_keys(nested, nested_fields, path=nested_path)
        if entity == "store_order" and "local_stock" in nested:
            _require_allowed_keys(
                nested["local_stock"],
                _LOCAL_STOCK_FIELDS,
                path=f"{nested_path}.local_stock",
            )
        if entity == "store_quote_request" and "offers" in nested:
            for offer_index, offer in enumerate(_require_object_list(nested["offers"], path=f"{nested_path}.offers")):
                _require_allowed_keys(
                    offer,
                    _QUOTE_OFFER_FIELDS,
                    path=f"{nested_path}.offers[{offer_index}]",
                )


def _validate_quote_vin_photo(photo: Any, *, path: str) -> None:
    if photo is None:
        return
    _require_allowed_keys(photo, _QUOTE_VIN_PHOTO_FIELDS, path=path)
    sha256 = photo.get("sha256")
    content_type = photo.get("content_type")
    byte_size = photo.get("byte_size")
    width = photo.get("width")
    height = photo.get("height")
    if not isinstance(sha256, str) or re.fullmatch(r"[a-f0-9]{64}", sha256) is None:
        raise ValueError(f"{path}.sha256 is invalid")
    if content_type != "image/jpeg":
        raise ValueError(f"{path}.content_type is invalid")
    dimensions = (byte_size, width, height)
    if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in dimensions):
        raise ValueError(f"{path} dimensions are invalid")
    if byte_size > 10 * 1024 * 1024 or width * height > 24_000_000:
        raise ValueError(f"{path} exceeds the allowed limits")


def _validate_entity_scalar_types(item: dict[str, Any], *, path: str) -> None:
    if "price_retail" in item:
        price = item["price_retail"]
        if type(price) not in (int, float) or price < 0 or (isinstance(price, float) and not math.isfinite(price)):
            raise ValueError(f"{path}.price_retail must be a finite nonnegative amount")
    if _ARMTEK_TERMS_FIELDS.intersection(item):
        _validate_armtek_terms(item, path=path)
    if _SUPPLIER_RECEIVING_FIELDS.intersection(item):
        _validate_supplier_receiving_terms(item, path=path)
    if "has_estimate_draft" in item and not isinstance(item["has_estimate_draft"], bool):
        raise ValueError(f"{path}.has_estimate_draft must be boolean")
    if "payment_status" in item and item["payment_status"] not in ("PAYMENT_REQUIRED", "PAID"):
        raise ValueError(f"{path}.payment_status is invalid")
    paid_at = item.get("paid_at")
    if paid_at is not None:
        if not isinstance(paid_at, str) or len(paid_at) > 64 or "T" not in paid_at:
            raise ValueError(f"{path}.paid_at must be an ISO datetime or null")
        if datetime.fromisoformat(paid_at).tzinfo is None:
            raise ValueError(f"{path}.paid_at must include a timezone")


def _validate_quote_full_collection_counts(item: dict[str, Any], *, path: str) -> None:
    items_count = item.get("items_count")
    items_has_more = item.get("items_has_more")
    notes_count = item.get("notes_count")
    if not isinstance(items_count, int) or isinstance(items_count, bool) or items_count < 0:
        raise ValueError(f"{path}.items_count must be a non-negative integer")
    if not isinstance(items_has_more, bool):
        raise ValueError(f"{path}.items_has_more must be boolean")
    if not isinstance(notes_count, int) or isinstance(notes_count, bool) or notes_count < 0:
        raise ValueError(f"{path}.notes_count must be a non-negative integer")
    items = _require_object_list(item.get("items"), path=f"{path}.items")
    notes = _require_object_list(item.get("notes"), path=f"{path}.notes")
    if items_has_more is False and len(items) != items_count:
        raise ValueError(f"{path}.items is incomplete")
    if items_has_more is True and len(items) >= items_count:
        raise ValueError(f"{path}.items_has_more is inconsistent")
    if len(notes) != notes_count:
        raise ValueError(f"{path}.notes is incomplete")


def _validate_entity_full_collections(item: dict[str, Any], *, entity: str, detail: str, path: str) -> None:
    if entity == "store_quote_request" and detail in {"full", "full_with_vin_photo"}:
        _validate_quote_full_collection_counts(item, path=path)


def _validate_entity_projection(
    item: dict[str, Any],
    *,
    expected_entity: str | None = None,
    detail: str = "summary",
    path: str,
) -> None:
    entity = str(item.get("entity_type") or item.get("entity") or expected_entity or "")
    if entity not in STORE_ENTITIES:
        raise ValueError(f"{path} has an unsupported Store entity")
    for alias in ("entity", "entity_type"):
        if item.get(alias) not in (None, "", entity):
            raise ValueError(f"{path}.{alias} does not match the Store entity")
    if expected_entity is not None and entity != expected_entity:
        raise ValueError(f"{path} does not match the requested Store entity")
    allowed = _ENTITY_BASE_FIELDS | _ENTITY_SUMMARY_FIELDS[entity]
    if detail in {"full", "full_with_vin_photo"}:
        allowed |= _ENTITY_FULL_FIELDS[entity]
    if detail == "full_with_vin_photo" and entity == "store_quote_request":
        allowed |= {"vin_photo"}
    _require_allowed_keys(item, allowed, path=path)
    _validate_entity_scalar_types(item, path=path)

    if "counts" in item:
        _require_allowed_keys(item["counts"], _STORE_STATE_COUNT_FIELDS, path=f"{path}.counts")
    if "locations" in item:
        for index, location in enumerate(_require_object_list(item["locations"], path=f"{path}.locations")):
            _require_allowed_keys(
                location,
                _PART_LOCATION_FIELDS,
                path=f"{path}.locations[{index}]",
            )
    if "items" in item:
        _validate_entity_items(item, entity=entity, path=path)
    if "notes" in item:
        if entity != "store_quote_request":
            raise ValueError(f"{path}.notes is not allowed for {entity}")
        for index, note in enumerate(_require_object_list(item["notes"], path=f"{path}.notes")):
            _require_allowed_keys(note, _QUOTE_NOTE_FIELDS, path=f"{path}.notes[{index}]")
    _validate_entity_full_collections(item, entity=entity, detail=detail, path=path)
    if "vin_photo" in item:
        if entity != "store_quote_request" or detail != "full_with_vin_photo":
            raise ValueError(f"{path}.vin_photo is not allowed for this detail level")
        _validate_quote_vin_photo(item["vin_photo"], path=f"{path}.vin_photo")
    if "data_quality_warnings" in item:
        warnings = item["data_quality_warnings"]
        if not isinstance(warnings, list) or any(
            not isinstance(value, str) or re.fullmatch(r"[a-z0-9_]{1,120}", value) is None for value in warnings
        ):
            raise ValueError(f"{path}.data_quality_warnings must contain fixed codes")
    if "allowed_entities" in item:
        entities = item["allowed_entities"]
        if not isinstance(entities, list) or any(value not in STORE_ENTITIES for value in entities):
            raise ValueError(f"{path}.allowed_entities contains an unsupported entity")


def _validate_digest_ref_id(value: Any, *, path: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_ENTITY_ID_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError(f"{path} must be a bounded opaque id")


def _validate_digest_related_refs(item: dict[str, Any], *, entity: str, path: str) -> None:
    if "related_refs" not in item:
        return
    refs = _require_object_list(item["related_refs"], path=f"{path}.related_refs")
    remaining = list(STORE_CHANGE_FEED_RELATED_ENTITIES.get(entity, ()))
    if not refs or len(refs) > len(remaining):
        raise ValueError(f"{path}.related_refs exceeds the entity relation contract")
    for index, ref in enumerate(refs):
        ref_path = f"{path}.related_refs[{index}]"
        _require_allowed_keys(ref, _DIGEST_RELATED_REF_FIELDS, path=ref_path)
        ref_entity = ref.get("entity_type")
        if ref_entity not in remaining:
            raise ValueError(f"{ref_path} has an unsupported relation")
        remaining.remove(ref_entity)
        _validate_digest_ref_id(ref.get("entity_id"), path=f"{ref_path}.entity_id")


def _validate_digest_owner_read(item: dict[str, Any], *, entity: str, path: str) -> None:
    owner_read = item.get("owner_read")
    _require_allowed_keys(owner_read, _DIGEST_OWNER_READ_FIELDS, path=f"{path}.owner_read")
    table, primary_key = STORE_CHANGE_FEED_SOURCES[entity]
    expected: dict[str, Any] = {
        "transport": "store_owner_api",
        "capability_source": "live_openapi",
        "source_table": table,
        "primary_key": primary_key,
        "entity_id": item["entity_id"],
    }
    if "related_refs" in item:
        expected["related_refs"] = item["related_refs"]
    if entity in {"store_cart_item", "store_favorite_item"}:
        expected["resolve_exact_via"] = "get_customer_admin_detail"
    if owner_read != expected:
        raise ValueError(f"{path}.owner_read does not match the compact reference")


def _validate_digest_projection(item: dict[str, Any], *, expected_entity: str | None = None, path: str) -> None:
    # Older Store releases emit business projections without feed metadata.
    if not (_DIGEST_CHANGE_FIELDS | _DIGEST_COMPACT_FIELDS).intersection(item):
        _validate_entity_projection(item, expected_entity=expected_entity, path=path)
        return
    entity = item.get("entity_type")
    if not isinstance(entity, str) or entity not in STORE_CHANGE_FEED_ENTITY_TYPES:
        raise ValueError(f"{path} has an unsupported Store change-feed entity")
    if expected_entity is not None and entity != expected_entity:
        raise ValueError(f"{path} does not match the requested Store entity")
    if item.get("entity") != entity:
        raise ValueError(f"{path}.entity does not match the Store change-feed entity")
    _validate_digest_ref_id(item.get("entity_id"), path=f"{path}.entity_id")
    if item.get("id") != item["entity_id"]:
        raise ValueError(f"{path}.id does not match the Store change-feed id")
    change_kind = item.get("change_kind")
    if not isinstance(change_kind, str) or change_kind not in STORE_CHANGE_KINDS:
        raise ValueError(f"{path}.change_kind is invalid")
    updated_at = item.get("updated_at")
    if not isinstance(updated_at, str) or len(updated_at) > 64 or "T" not in updated_at:
        raise ValueError(f"{path}.updated_at must be an ISO datetime")
    if datetime.fromisoformat(updated_at).tzinfo is None:
        raise ValueError(f"{path}.updated_at must include a timezone")
    if "deleted" in item and not isinstance(item["deleted"], bool):
        raise ValueError(f"{path}.deleted must be boolean")
    _validate_digest_related_refs(item, entity=entity, path=path)
    if entity in STORE_CHANGE_FEED_COMPATIBILITY_ENTITIES:
        projection = {key: value for key, value in item.items() if key not in _DIGEST_CHANGE_FIELDS}
        if item.get("deleted") is True:
            _require_allowed_keys(projection, _ENTITY_BASE_FIELDS, path=path)
        _validate_entity_projection(projection, path=path)
        return
    _require_allowed_keys(item, _ENTITY_BASE_FIELDS | _DIGEST_CHANGE_FIELDS | _DIGEST_COMPACT_FIELDS, path=path)
    if item.get("compact_ref") is not True or not isinstance(item.get("deleted"), bool):
        raise ValueError(f"{path} requires a compact reference and boolean deleted marker")
    detail_access = STORE_CHANGE_FEED_SAFE_REF_ACCESS.get(entity)
    if detail_access is not None:
        if item.get("safe_ref_only") is not True or item.get("detail_access") != detail_access or "owner_read" in item:
            raise ValueError(f"{path} requires the safe-ref-only security descriptor")
    else:
        if "safe_ref_only" in item or "detail_access" in item:
            raise ValueError(f"{path} has an unexpected security descriptor")
        _validate_digest_owner_read(item, entity=entity, path=path)


def _validate_digest_summary(summary: dict[str, Any]) -> None:
    _require_allowed_keys(summary, _DIGEST_SUMMARY_FIELDS, path="summary")
    for key in ("changed_quote_requests",):
        if key in summary:
            for index, item in enumerate(_require_object_list(summary[key], path=f"summary.{key}")):
                _validate_digest_projection(
                    item,
                    expected_entity="store_quote_request",
                    path=f"summary.{key}[{index}]",
                )
    if "changed_orders" in summary:
        for index, order in enumerate(_require_object_list(summary["changed_orders"], path="summary.changed_orders")):
            _require_allowed_keys(
                order,
                _CHANGED_ORDER_FIELDS,
                path=f"summary.changed_orders[{index}]",
            )
            if "items" in order:
                for item_index, item in enumerate(
                    _require_object_list(order["items"], path=f"summary.changed_orders[{index}].items")
                ):
                    _require_allowed_keys(
                        item,
                        _CHANGED_ORDER_ITEM_FIELDS,
                        path=f"summary.changed_orders[{index}].items[{item_index}]",
                    )
    if "order_status_distribution" in summary:
        for index, item in enumerate(
            _require_object_list(
                summary["order_status_distribution"],
                path="summary.order_status_distribution",
            )
        ):
            _require_allowed_keys(
                item,
                _STATUS_DISTRIBUTION_FIELDS,
                path=f"summary.order_status_distribution[{index}]",
            )
    if "inventory" in summary:
        inventory = summary["inventory"]
        _require_allowed_keys(inventory, _INVENTORY_FIELDS, path="summary.inventory")
        if "low_stock_items" in inventory:
            for index, item in enumerate(
                _require_object_list(inventory["low_stock_items"], path="summary.inventory.low_stock_items")
            ):
                _require_allowed_keys(
                    item,
                    _LOW_STOCK_ITEM_FIELDS,
                    path=f"summary.inventory.low_stock_items[{index}]",
                )
    for key in ("latest_receipts", "latest_shipments"):
        if key in summary:
            for index, item in enumerate(_require_object_list(summary[key], path=f"summary.{key}")):
                _require_allowed_keys(
                    item,
                    _COMPACT_OPERATION_FIELDS,
                    path=f"summary.{key}[{index}]",
                )
    if "marketplace_errors" in summary:
        errors = summary["marketplace_errors"]
        _require_allowed_keys(errors, _MARKETPLACE_ERRORS_FIELDS, path="summary.marketplace_errors")
        if "retention" in errors:
            _validate_export_retention(errors["retention"], path="summary.marketplace_errors.retention")
        if "latest" in errors:
            for index, item in enumerate(
                _require_object_list(errors["latest"], path="summary.marketplace_errors.latest")
            ):
                _require_allowed_keys(
                    item,
                    _MARKETPLACE_ERROR_ITEM_FIELDS,
                    path=f"summary.marketplace_errors.latest[{index}]",
                )


def _validate_export_retention(retention: Any, *, path: str) -> None:
    _require_allowed_keys(retention, _MARKETPLACE_EXPORT_RETENTION_FIELDS, path=path)
    hours = retention.get("full_history_hours")
    if (
        not isinstance(retention.get("enabled"), bool)
        or not isinstance(hours, int)
        or isinstance(hours, bool)
        or hours <= 0
        or retention.get("counts_scope") != "retained_records"
    ):
        raise ValueError(f"invalid Store retention metadata at {path}")


def _validate_runtime_summary(summary: dict[str, Any]) -> None:
    _require_allowed_keys(summary, _RUNTIME_SUMMARY_FIELDS, path="summary")
    if "cursor_versions" in summary:
        _require_allowed_keys(summary["cursor_versions"], _CURSOR_VERSION_FIELDS, path="summary.cursor_versions")
    if "change_feed" in summary:
        _require_allowed_keys(summary["change_feed"], _CHANGE_FEED_FIELDS, path="summary.change_feed")
    if "features" in summary:
        _require_allowed_keys(summary["features"], _RUNTIME_FEATURE_FIELDS, path="summary.features")
    if "state" in summary:
        _validate_entity_projection(
            summary["state"],
            expected_entity="store_state",
            detail="full",
            path="summary.state",
        )


def _validate_bootstrap_snapshot(summary: dict[str, Any]) -> None:
    _require_allowed_keys(summary, _BOOTSTRAP_SUMMARY_FIELDS, path="summary")
    if "inventory" in summary:
        inventory_fields = _INVENTORY_FIELDS - {"low_stock_items"}
        _require_allowed_keys(summary["inventory"], inventory_fields, path="summary.inventory")
    marketplaces = summary.get("marketplaces")
    if marketplaces is not None:
        _require_allowed_keys(marketplaces, _BOOTSTRAP_MARKETPLACES_FIELDS, path="summary.marketplaces")
        if "listing_status" in marketplaces:
            _require_allowed_keys(
                marketplaces["listing_status"],
                _BOOTSTRAP_LISTING_STATUS_FIELDS,
                path="summary.marketplaces.listing_status",
            )
        if "export_job_status" in marketplaces:
            _require_allowed_keys(
                marketplaces["export_job_status"],
                _BOOTSTRAP_EXPORT_STATUS_FIELDS,
                path="summary.marketplaces.export_job_status",
            )
        if "export_errors" in marketplaces:
            report = marketplaces["export_errors"]
            _require_allowed_keys(report, _BOOTSTRAP_ERROR_REPORT_FIELDS, path="summary.marketplaces.export_errors")
            if "retention" in report:
                _validate_export_retention(report["retention"], path="summary.marketplaces.export_errors.retention")
            if "counts" in report:
                _require_allowed_keys(
                    report["counts"],
                    _BOOTSTRAP_ERROR_COUNT_FIELDS,
                    path="summary.marketplaces.export_errors.counts",
                )
            for index, item in enumerate(
                _require_object_list(report.get("latest", []), path="summary.marketplaces.export_errors.latest")
            ):
                _require_allowed_keys(
                    item,
                    _BOOTSTRAP_ERROR_ITEM_FIELDS,
                    path=f"summary.marketplaces.export_errors.latest[{index}]",
                )


def _validate_error_payload(payload: dict[str, Any]) -> None:
    _require_allowed_keys(payload["summary"], _ERROR_SUMMARY_FIELDS, path="summary")
    if "details" in payload["summary"]:
        details = payload["summary"]["details"]
        _require_allowed_keys(details, _ERROR_DETAIL_FIELDS, path="summary.details")
        if "issues" in details:
            for index, issue in enumerate(_require_object_list(details["issues"], path="summary.details.issues")):
                _require_allowed_keys(
                    issue,
                    _VALIDATION_ISSUE_FIELDS,
                    path=f"summary.details.issues[{index}]",
                )
    _require_allowed_keys(payload["meta"], _ERROR_META_FIELDS | {"snapshot_at"}, path="meta")
    if payload.get("items") or payload.get("changes"):
        raise ValueError("Store error envelopes cannot contain entity payloads")


def _validate_action_binding(
    payload: dict[str, Any], *, response_contract: str, request_body: dict[str, Any] | None
) -> None:
    if not payload["ok"] or response_contract != "action" or request_body is None:
        return
    for field in ("mode", "target_id"):
        if field in payload["summary"] and payload["summary"][field] != request_body[field]:
            raise ValueError("Store action response binding mismatch")
    response_mode = {"dry_run": "dry_run", "applied": "apply"}.get(payload["status"])
    if response_mode is not None and response_mode != request_body["mode"]:
        raise ValueError("Store action response status mismatch")


def _validate_action_payload(payload: dict[str, Any], operation: str) -> None:
    summary = payload["summary"]
    _require_allowed_keys(summary, _ACTION_SUMMARY_FIELDS, path="summary")
    if summary.get("operation") not in (None, "", operation):
        raise ValueError("Store action response operation mismatch")
    result = summary.get("result")
    if result is not None:
        _require_allowed_keys(result, _ACTION_RESULT_FIELDS[operation], path="summary.result")
        if operation in {"mark_order_ready", "set_order_payment_status"}:
            payment_result = result
            if result.get("paid_at") == "generated_on_apply":
                if not (
                    operation == "set_order_payment_status"
                    and payload.get("status") == summary.get("mode") == "dry_run"
                    and result.get("payment_status") == "PAID"
                ):
                    raise ValueError("summary.result.paid_at preview is invalid")
                payment_result = {**result, "paid_at": None}
            _validate_entity_scalar_types(payment_result, path="summary.result")
    for index, change in enumerate(payload.get("changes") or []):
        _require_allowed_keys(change, _ACTION_CHANGE_FIELDS, path=f"changes[{index}]")
        if change.get("field") not in _ACTION_ALLOWED_CHANGE_NAMES[operation]:
            raise ValueError("Store action returned a non-allowlisted change field")
    if payload.get("items"):
        raise ValueError("Store action envelopes cannot contain read items")
    _require_allowed_keys(payload["meta"], _ACTION_META_FIELDS | {"snapshot_at"}, path="meta")
    effects = payload["meta"].get("effects", [])
    if not isinstance(effects, list) or any(not isinstance(effect, dict) for effect in effects):
        raise ValueError("meta.effects must be an object list")
    if operation == "set_order_payment_status" and (
        effects or payload["meta"].get("external_effect_state", "NOT_APPLICABLE") != "NOT_APPLICABLE"
    ):
        raise ValueError("Store payment status action cannot return external effects")
    for index, effect in enumerate(effects):
        effect_name = str(effect.get("effect") or "")
        allowed = _ACTION_EFFECT_FIELDS.get(effect_name)
        if allowed is None:
            raise ValueError("Store action returned a non-allowlisted external effect")
        _require_allowed_keys(effect, allowed, path=f"meta.effects[{index}]")


def _validate_armtek_terms(item: dict[str, Any], *, path: str) -> None:
    if item.get("provider") != "armtek":
        raise ValueError(f"{path} delivery terms require provider=armtek")
    for field in _ARMTEK_DELIVERY_DATE_FIELDS:
        value = item.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > 35 or "T" not in value:
            raise ValueError(f"{path}.{field} must be an ISO datetime or null")
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError(f"{path}.{field} must include a timezone")
    probability = item.get("delivery_probability_percent")
    if probability is not None and (
        not isinstance(probability, str) or _ARMTEK_PERCENT_PATTERN.fullmatch(probability) is None
    ):
        raise ValueError(f"{path}.delivery_probability_percent is invalid")


def _validate_supplier_receiving_terms(item: dict[str, Any], *, path: str) -> None:
    if item.get("provider") not in {"rossko", "berg"}:
        raise ValueError(f"{path} receiving terms require provider=rossko or provider=berg")
    pickup_day = item.get("pickup_date")
    if pickup_day is not None:
        if not isinstance(pickup_day, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", pickup_day) is None:
            raise ValueError(f"{path}.pickup_date must be an ISO date")
        date.fromisoformat(pickup_day)
    deadline = item.get("supplier_valid_until")
    if deadline is not None:
        if not isinstance(deadline, str) or _SUPPLIER_DEADLINE_PATTERN.fullmatch(deadline) is None:
            raise ValueError(f"{path}.supplier_valid_until must be an ISO datetime with a timezone")
        datetime.fromisoformat(deadline)
    if "sourcing_proof" in item or "quote_delivery" in item:
        proof = item.get("sourcing_proof")
        delivery = item.get("quote_delivery")
        if (
            not isinstance(proof, str)
            or len(proof) > 900
            or not proof.startswith(f"{item['provider']}.")
            or _SUPPLIER_PROOF_PATTERN.fullmatch(proof) is None
            or not isinstance(delivery, str)
            or not delivery.strip()
            or len(delivery) > 100
            or pickup_day is None
            or item.get("price_basis") != "CONFIRMED_PURCHASE"
        ):
            raise ValueError(f"{path} has incomplete supplier quote evidence")


def _validate_search_payload(payload: dict[str, Any], expected_entity: str | None) -> None:
    summary = payload["summary"]
    allowed_fields = _SEARCH_SUMMARY_FIELDS
    if expected_entity == "store_sourcing_offer":
        allowed_fields = allowed_fields | {"armtek_status"}
    _require_allowed_keys(summary, allowed_fields, path="summary")
    if summary.get("entity") not in (None, "", expected_entity):
        raise ValueError("Store search response entity mismatch")
    items = payload.get("items") or []
    if "armtek_status" in summary:
        armtek_status = summary["armtek_status"]
        if not isinstance(armtek_status, str) or armtek_status not in _ARMTEK_SEARCH_STATUSES:
            raise ValueError("Store search returned an invalid ARMTEK status")
        has_armtek_offer = any(item.get("provider") == "armtek" for item in items)
        if (armtek_status == "returned") != has_armtek_offer:
            raise ValueError("Store ARMTEK status does not match the sourcing items")
    for index, item in enumerate(items):
        _validate_entity_projection(item, expected_entity=expected_entity, path=f"items[{index}]")
    if payload.get("changes"):
        raise ValueError("Store search cannot contain change payloads")


def _validate_contract_payload(
    payload: dict[str, Any],
    *,
    response_contract: str,
    expected_entity: str | None,
    expected_detail: str | None,
    expected_operation: str | None,
) -> None:
    if not payload["ok"]:
        _validate_error_payload(payload)
        return
    allowed_warnings = _WARNING_VALUES
    if (
        response_contract == "entity"
        and expected_entity == "store_quote_request"
        and expected_detail in {"full", "full_with_vin_photo"}
    ):
        allowed_warnings |= {_ACTIVE_QUOTE_OFFERS_WARNING}
    if any(warning not in allowed_warnings for warning in payload.get("warnings") or []):
        raise ValueError("Store response contains a non-allowlisted warning")
    if _SOURCING_WARNING_VALUES.intersection(payload.get("warnings") or []) and (
        response_contract != "search" or expected_entity != "store_sourcing_offer"
    ):
        raise ValueError("Store sourcing warnings are valid only for sourcing searches")
    if response_contract == "action" and expected_operation in STORE_MANAGEMENT_OPERATIONS:
        _validate_action_payload(payload, expected_operation)
        return
    _require_allowed_keys(payload["meta"], _READ_META_FIELDS, path="meta")
    if response_contract == "runtime":
        _validate_runtime_summary(payload["summary"])
        if payload.get("items") or payload.get("changes"):
            raise ValueError("runtime-status cannot contain entity payloads")
        return
    if response_contract == "bootstrap_snapshot":
        _validate_bootstrap_snapshot(payload["summary"])
        if payload.get("items") or payload.get("changes"):
            raise ValueError("bootstrap snapshot cannot contain entity payloads")
        if payload["page"].get("has_more") or payload["page"].get("next_cursor"):
            raise ValueError("bootstrap snapshot cannot require pagination")
        return
    if response_contract == "digest":
        _validate_digest_summary(payload["summary"])
        for collection_name in ("items", "changes"):
            for index, item in enumerate(payload.get(collection_name) or []):
                _validate_digest_projection(item, path=f"{collection_name}[{index}]")
        return
    if response_contract == "search":
        _validate_search_payload(payload, expected_entity)
        return
    if response_contract == "entity":
        _require_allowed_keys(payload["summary"], _ENTITY_CONTEXT_SUMMARY_FIELDS, path="summary")
        for index, item in enumerate(payload.get("items") or []):
            _validate_entity_projection(
                item,
                expected_entity=expected_entity,
                detail=expected_detail or "summary",
                path=f"items[{index}]",
            )
        if payload.get("changes"):
            raise ValueError("Store entity context cannot contain change payloads")
        return
    raise ValueError("unsupported Store response contract")


def _validate_snake_case_keys(value: Any, *, path: str = "", depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ValueError("store response exceeds maximum nesting depth")
    if isinstance(value, dict):
        if len(value) > MAX_JSON_CONTAINER_ITEMS:
            raise ValueError("store response object is too wide")
        for raw_key, nested in value.items():
            key = str(raw_key)
            if _SNAKE_CASE_KEY.fullmatch(key) is None:
                raise ValueError(f"non-snake-case key at {path or '<root>'}")
            _validate_snake_case_keys(
                nested,
                path=f"{path}.{key}" if path else key,
                depth=depth + 1,
            )
    elif isinstance(value, list):
        if len(value) > MAX_JSON_CONTAINER_ITEMS:
            raise ValueError("store response list is too wide")
        for index, nested in enumerate(value):
            _validate_snake_case_keys(nested, path=f"{path}[{index}]", depth=depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("store response contains a non-finite number")


def _redact_payload(
    value: Any,
    *,
    key: str = "",
    depth: int = 0,
    allow_quote_pii: bool = False,
) -> Any:
    if depth > MAX_JSON_DEPTH:
        raise ValueError("store response exceeds maximum nesting depth")
    normalized_key = str(key or "").casefold()
    if _key_requires_redaction(normalized_key, allow_quote_pii=allow_quote_pii):
        return "[redacted]"
    if isinstance(value, dict):
        if len(value) > MAX_JSON_CONTAINER_ITEMS:
            raise ValueError("store response object is too wide")
        return {
            str(nested_key): _redact_payload(
                nested_value,
                key=str(nested_key),
                depth=depth + 1,
                allow_quote_pii=allow_quote_pii,
            )
            for nested_key, nested_value in value.items()
        }
    if isinstance(value, list):
        if len(value) > MAX_JSON_CONTAINER_ITEMS:
            raise ValueError("store response list is too wide")
        return [
            _redact_payload(
                item,
                key=key,
                depth=depth + 1,
                allow_quote_pii=allow_quote_pii,
            )
            for item in value
        ]
    return value


def _key_requires_redaction(key: str, *, allow_quote_pii: bool = False) -> bool:
    normalized = str(key or "").strip().casefold()
    if normalized in _ALWAYS_REDACT_KEYS:
        return True
    if not allow_quote_pii and normalized in (_IDENTIFIER_REDACT_KEYS | _CONTACT_REDACT_KEYS):
        return True
    key_tokens = set(normalized.split("_"))
    if key_tokens & {"password", "secret", "token"}:
        return True
    if allow_quote_pii:
        return normalized.endswith(("_api_key", "_secret", "_token"))
    return normalized.endswith(
        (
            "_address",
            "_api_key",
            "_email",
            "_license_plate",
            "_phone",
            "_vin",
        )
    )
