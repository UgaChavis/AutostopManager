from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Protocol

from .action_contract import prepare_action_contract
from .agent_gateway import agent_envelope
from .storage import (
    ACTIVE_WORKFLOW_STATES,
    STORE_QUOTE_CONDUCTOR_LEDGER_INTENT,
    STORE_QUOTE_CONDUCTOR_LEDGER_OPERATION,
    STORE_QUOTE_CONDUCTOR_LEDGER_WORKFLOW_ID,
    STORE_QUOTE_CONDUCTOR_PHASES,
    StoreState,
)
from .store_owner_api import QUOTE_SERVICE_WARRANTY_UNCONFIGURED, StoreOwnerApiClient


STORE_QUOTE_CONDUCTOR_FORMAT = "store_quote_conductor_v1"
_HASH = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,159}$")
_WRITE_OPERATIONS = frozenset({"draft", "publish", "reopen", "order"})
STORE_QUOTE_CONDUCTOR_OPERATIONS = frozenset(
    {
        "price_preview",
        "start",
        "status",
        "evidence",
        "draft",
        "publish",
        "reopen",
        "order",
        "handoff",
        "decline",
    }
)
_EVIDENCE_FLAGS = frozenset(
    {
        "fitment_confirmed",
        "catalog_number_confirmed",
        "availability_confirmed",
        "delivery_confirmed",
        "customer_price_confirmed",
        "warranty_confirmed",
    }
)
_EVIDENCE_LABEL = re.compile(r"^[a-z][a-z0-9_.:-]{0,79}$")
_STALE_EVIDENCE_ERRORS = frozenset(
    {
        "QUOTE_ESTIMATE_DELIVERY_EXPIRED",
        "QUOTE_ESTIMATE_SOURCING_REQUIRED",
        "QUOTE_ESTIMATE_SOURCING_CHANGED",
    }
)
_QUOTE_REJECTIONS = _STALE_EVIDENCE_ERRORS | {
    "QUOTE_ESTIMATE_RELATIVE_DELIVERY_DATE",
    QUOTE_SERVICE_WARRANTY_UNCONFIGURED,
}


@dataclass(frozen=True)
class QuoteEstimateSnapshot:
    """A redacted Store projection used for concurrency and exact readback only."""

    updated_at: str
    status: str
    provenance: str | None
    entries_hash: str
    entries_count: int
    coverage_hash: str
    coverage_count: int
    warranty_present: bool
    published_snapshot_hash: str | None
    has_quote_offers: bool
    converted_order_ref_sha256: str | None
    published_response_hash: str | None = None
    order_under_review: bool = False
    has_positions: bool = False

    def compact(self) -> dict[str, Any]:
        return {
            "updated_at": self.updated_at,
            "status": self.status,
            "provenance": self.provenance,
            "entries_hash": self.entries_hash or None,
            "entries_count": self.entries_count,
            "coverage_hash": self.coverage_hash or None,
            "coverage_count": self.coverage_count,
            "warranty_present": self.warranty_present,
            "published_snapshot_hash": self.published_snapshot_hash,
            "has_quote_offers": self.has_quote_offers,
            "converted_order_present": self.converted_order_ref_sha256 is not None,
        }


class StoreQuoteGateway(Protocol):
    """Narrow Store capability surface; callers never select raw owner operations."""

    def get_estimate_draft(self, *, quote_request_id: str) -> dict[str, Any]: ...

    def replace_estimate_draft(
        self,
        *,
        quote_request_id: str,
        entries: list[dict[str, Any]],
        coverage: list[dict[str, Any]],
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]: ...

    def submit_estimate(
        self,
        *,
        quote_request_id: str,
        customer_response: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]: ...

    def reopen_estimate(
        self,
        *,
        quote_request_id: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]: ...

    def confirm_estimate_order_from_telegram(
        self,
        *,
        quote_request_id: str,
        published_snapshot_hash: str,
        consent_context_hash: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class _OwnerOperation:
    operation_id: str
    method: str
    owner_intent: str


class StoreQuoteOwnerApi:
    """Typed facade over the owner transport for the five quote-estimate operations only."""

    _operations: ClassVar[dict[str, _OwnerOperation]] = {
        "get": _OwnerOperation(
            operation_id="get_estimate_draft",
            method="GET",
            owner_intent="store_quote_conductor_read_estimate",
        ),
        "draft": _OwnerOperation(
            operation_id="replace_estimate_draft",
            method="POST",
            owner_intent="store_quote_conductor_replace_estimate",
        ),
        "publish": _OwnerOperation(
            operation_id="submit_estimate",
            method="POST",
            owner_intent="store_quote_conductor_submit_estimate",
        ),
        "reopen": _OwnerOperation(
            operation_id="reopen_estimate",
            method="POST",
            owner_intent="store_quote_conductor_reopen_estimate",
        ),
        "order": _OwnerOperation(
            operation_id="confirm_estimate_order_from_telegram",
            method="POST",
            owner_intent="store_quote_conductor_confirm_telegram_order",
        ),
    }

    def __init__(self, client: StoreOwnerApiClient) -> None:
        self._client = client

    def get_estimate_draft(self, *, quote_request_id: str) -> dict[str, Any]:
        return self._invoke("get", quote_request_id=quote_request_id, body=None, mode="read")

    def replace_estimate_draft(
        self,
        *,
        quote_request_id: str,
        entries: list[dict[str, Any]],
        coverage: list[dict[str, Any]],
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]:
        return self._invoke(
            "draft",
            quote_request_id=quote_request_id,
            body={"entries": entries, "coverage": coverage},
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            mode=mode,
            dry_run_proof=dry_run_proof,
        )

    def submit_estimate(
        self,
        *,
        quote_request_id: str,
        customer_response: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]:
        return self._invoke(
            "publish",
            quote_request_id=quote_request_id,
            body={"customerResponse": customer_response},
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            mode=mode,
            dry_run_proof=dry_run_proof,
        )

    def reopen_estimate(
        self,
        *,
        quote_request_id: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]:
        return self._invoke(
            "reopen",
            quote_request_id=quote_request_id,
            body=None,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            mode=mode,
            dry_run_proof=dry_run_proof,
        )

    def confirm_estimate_order_from_telegram(
        self,
        *,
        quote_request_id: str,
        published_snapshot_hash: str,
        consent_context_hash: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]:
        return self._invoke(
            "order",
            quote_request_id=quote_request_id,
            body={
                "publishedSnapshotHash": published_snapshot_hash,
                "consentContextHash": consent_context_hash,
            },
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            mode=mode,
            dry_run_proof=dry_run_proof,
        )

    def _invoke(
        self,
        name: str,
        *,
        quote_request_id: str,
        body: dict[str, Any] | None,
        mode: str,
        expected_revision: str | None = None,
        idempotency_key: str = "",
        correlation_id: str = "",
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]:
        operation = self._operations[name]
        prepared = self._client.prepare_invocation(
            operation_id=operation.operation_id,
            path_parameters={"quote_request_id": quote_request_id},
            body=body,
            expected_revision=expected_revision,
        )
        if not prepared.get("ok"):
            return prepared
        summary = _mapping(prepared.get("summary"))
        if not self._matches_expected_operation(summary, operation):
            return _owner_error("store_quote_owner_operation_contract_changed")
        return self._client.invoke(
            operation_id=operation.operation_id,
            mode=mode,
            path_parameters={"quote_request_id": quote_request_id},
            body=body,
            owner_intent=operation.owner_intent,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            expected_revision=expected_revision,
            dry_run_proof=dry_run_proof,
            expected_plan_hash=str(summary.get("plan_hash") or "") or None,
            _use_server_dry_run_revision=mode == "dry_run",
        )

    @staticmethod
    def _matches_expected_operation(summary: dict[str, Any], expected: _OwnerOperation) -> bool:
        # The owner client resolves the OpenAPI path from the operation id at
        # invocation time.  Keep this facade narrow by checking that stable id,
        # verb and discovered schema/plan rather than freezing a path template
        # that Store may legitimately revise.
        return (
            str(summary.get("operation_id") or "") == expected.operation_id
            and str(summary.get("method") or "").upper() == expected.method
            and _HASH.fullmatch(str(summary.get("schema_hash") or "")) is not None
            and _HASH.fullmatch(str(summary.get("plan_hash") or "")) is not None
        )


class StoreQuoteConductor:
    """Runs a quote request as one refs-only, CAS-protected Store workflow."""

    def __init__(
        self,
        *,
        store: StoreState,
        gateway: StoreQuoteGateway,
    ) -> None:
        self.store = store
        self.gateway = gateway

    def execute(
        self,
        *,
        operation: str,
        quote_request_id: str = "",
        run_id: int | None = None,
        expected_state_version: int | None = None,
        expected_revision: str = "",
        idempotency_key: str = "",
        correlation_id: str = "",
        entries: list[dict[str, Any]] | None = None,
        coverage: list[dict[str, Any]] | None = None,
        customer_response: str = "",
        evidence: dict[str, Any] | None = None,
        consent_context_hash: str = "",
        published_snapshot_hash: str = "",
        mode: str = "apply",
    ) -> dict[str, Any]:
        normalized = str(operation or "").strip().casefold().replace("-", "_")
        if normalized not in STORE_QUOTE_CONDUCTOR_OPERATIONS:
            return _error("store_quote_conductor_operation_invalid")
        if normalized == "price_preview":
            if mode != "dry_run":
                return _error("store_quote_price_preview_requires_dry_run")
            return _price_preview(evidence)
        if normalized == "status":
            return self._status(run_id=run_id, quote_request_id=quote_request_id)
        if normalized in _WRITE_OPERATIONS:
            return self._write(
                operation=normalized,
                run_id=run_id,
                quote_request_id=quote_request_id,
                expected_state_version=expected_state_version,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                entries=entries,
                coverage=coverage,
                customer_response=customer_response,
                consent_context_hash=consent_context_hash,
                published_snapshot_hash=published_snapshot_hash,
                mode=mode,
            )
        if str(mode or "").strip().casefold() != "apply":
            return _error("store_quote_conductor_ledger_operations_require_apply")
        if normalized == "start":
            return self._start(
                quote_request_id=quote_request_id,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
            )
        if normalized == "evidence":
            return self._record_evidence(
                run_id=run_id,
                quote_request_id=quote_request_id,
                expected_state_version=expected_state_version,
                evidence=evidence,
            )
        if normalized == "handoff":
            return self._handoff(
                run_id=run_id,
                quote_request_id=quote_request_id,
                expected_state_version=expected_state_version,
                reason="store_quote_conductor_handoff",
            )
        return self._decline(
            run_id=run_id,
            quote_request_id=quote_request_id,
            expected_state_version=expected_state_version,
        )

    def _start(
        self,
        *,
        quote_request_id: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> dict[str, Any]:
        invalid = _run_identifiers_invalid(quote_request_id, idempotency_key, correlation_id)
        if invalid:
            return _error(invalid)
        snapshot_result = self._read_snapshot(quote_request_id)
        if not snapshot_result["ok"]:
            return _error(str(snapshot_result["error_code"]))
        snapshot: QuoteEstimateSnapshot = snapshot_result["snapshot"]
        if expected_revision and expected_revision != snapshot.updated_at:
            return _error("store_quote_conductor_expected_revision_stale", status="conflict")
        effective_revision = snapshot.updated_at
        target_hash = _quote_ref_sha256(quote_request_id)
        scope = {
            "operation": STORE_QUOTE_CONDUCTOR_LEDGER_OPERATION,
            "workflow_id": STORE_QUOTE_CONDUCTOR_LEDGER_WORKFLOW_ID,
            "domain": "store",
            "source": "store_quote_conductor",
            "correlation_id": correlation_id,
            "target_entity": "store_quote_request",
            "target_ref_sha256": target_hash,
            "expected_revision_sha256": _sha256(effective_revision),
        }
        started = self.store.start_store_quote_conductor_run(
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            scope=scope,
            active_target_ref_sha256=target_hash,
        )
        if not started.get("ok"):
            return _error(str(started.get("error") or "store_quote_conductor_start_failed"))
        run = self._run_from_started(started)
        if run is None:
            return _error("store_quote_conductor_run_invalid")
        # A repeated start must not reset a persisted phase or its CAS version.
        # Only an exact-key replay of an uninitialized planned run may finish
        # the checkpoint left missing by an interrupted first start.
        if started.get("active_target_deduplicated") or (
            started.get("deduplicated") and (run.get("status") != "planned" or run.get("checkpoint") != {})
        ):
            technical = {"deduplicated": True}
            if started.get("active_target_deduplicated"):
                technical["active_target_deduplicated"] = True
            return _envelope(
                ok=True,
                status=str(run.get("status") or "planned"),
                run=run,
                technical=technical,
            )
        checkpoint = self._checkpoint(
            run,
            phase="new",
            expected_revision=snapshot.updated_at,
            technical={"snapshot_at": _sha256(snapshot.updated_at)},
        )
        if not checkpoint.get("ok"):
            return _error(str(checkpoint.get("error") or "store_quote_conductor_checkpoint_failed"), run=run)
        refreshed = self._get_run(int(run["id"]), quote_request_id)
        if conflict_reason := _snapshot_handoff_reason(snapshot):
            return self._handoff_from_run(refreshed if refreshed.get("ok") else run, reason=conflict_reason)
        return _envelope(
            ok=True,
            status="planned",
            run=refreshed if refreshed.get("ok") else run,
            technical={"snapshot": snapshot.compact(), "deduplicated": bool(started.get("deduplicated"))},
        )

    def _status(self, *, run_id: int | None, quote_request_id: str) -> dict[str, Any]:
        run = self._get_run(run_id, quote_request_id)
        if not run.get("ok"):
            return _error(str(run.get("error") or "store_quote_conductor_run_not_found"))
        return _envelope(ok=True, status=str(run["status"]), run=run)

    def _record_evidence(
        self,
        *,
        run_id: int | None,
        quote_request_id: str,
        expected_state_version: int | None,
        evidence: dict[str, Any] | None,
    ) -> dict[str, Any]:
        run = self._require_active_run(run_id, quote_request_id, expected_state_version)
        if not run.get("ok"):
            return _error(str(run.get("error")))
        executing = self._ensure_executing(run)
        if not executing.get("ok"):
            return _error(str(executing.get("error")), run=run)
        run = executing["run"]
        if _phase(run) not in {"new", "revision_needed", "evidence_ready", "draft_saved"}:
            return _error("store_quote_conductor_evidence_phase_invalid", run=run, status="conflict")
        assessment = assess_quote_evidence(evidence)
        if not assessment["ok"]:
            return self._handoff_from_run(run, reason="store_quote_conductor_evidence_handoff")
        checkpoint = self._checkpoint(
            run,
            phase="evidence_ready",
            technical={
                "evidence_hash": str(assessment["evidence_hash"]),
                "entries_hash": None,
                "counts": {"offers": int(assessment["offer_count"])},
            },
        )
        if not checkpoint.get("ok"):
            return _error(str(checkpoint.get("error") or "store_quote_conductor_checkpoint_failed"), run=run)
        current = self._get_run(int(run["id"]), quote_request_id)
        return _envelope(
            ok=True,
            status="executing",
            run=current if current.get("ok") else run,
            technical={"evidence_hash": assessment["evidence_hash"], "offer_count": assessment["offer_count"]},
        )

    def _write(
        self,
        *,
        operation: str,
        run_id: int | None,
        quote_request_id: str,
        expected_state_version: int | None,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        entries: list[dict[str, Any]] | None,
        coverage: list[dict[str, Any]] | None,
        customer_response: str,
        consent_context_hash: str,
        published_snapshot_hash: str,
        mode: str,
    ) -> dict[str, Any]:
        if str(mode or "").strip().casefold() not in {"dry_run", "apply"}:
            return _error("store_quote_conductor_write_mode_invalid")
        invalid = _run_identifiers_invalid(quote_request_id, idempotency_key, correlation_id)
        if invalid or not str(expected_revision or "").strip():
            return _error(invalid or "store_quote_conductor_expected_revision_required")
        run = self._require_active_run(run_id, quote_request_id, expected_state_version)
        if not run.get("ok"):
            return _error(str(run.get("error")))
        preview = str(mode).strip().casefold() == "dry_run"
        if not preview:
            executing = self._ensure_executing(run)
            if not executing.get("ok"):
                return _error(str(executing.get("error")), run=run)
            run = executing["run"]
        if _sha256(expected_revision) != _checkpoint_value(run, "expected_revision_sha256"):
            return _error("store_quote_conductor_expected_revision_stale", run=run, status="conflict")
        phase_error = _write_phase_error(operation, _phase(run))
        if phase_error:
            return _error(phase_error, run=run, status="conflict")
        request = _write_request(
            operation=operation,
            entries=entries,
            coverage=coverage,
            customer_response=customer_response,
            consent_context_hash=consent_context_hash,
            published_snapshot_hash=published_snapshot_hash,
            checkpoint=run.get("checkpoint"),
        )
        if not request["ok"]:
            return _error(str(request["error_code"]), run=run)
        snapshot_result = self._read_snapshot(quote_request_id)
        if not snapshot_result["ok"]:
            return _error(str(snapshot_result["error_code"]), run=run)
        before: QuoteEstimateSnapshot = snapshot_result["snapshot"]
        if before.updated_at != expected_revision:
            return _error("store_quote_conductor_expected_revision_stale", run=run, status="conflict")
        conflict_reason = _snapshot_handoff_reason(before)
        if conflict_reason:
            return (
                _error(conflict_reason, run=run, status="conflict")
                if preview
                else self._handoff_from_run(run, reason=conflict_reason)
            )
        if operation == "publish" and (
            before.has_positions != bool(request["contract_changes"]["entries_count"])
            or before.entries_hash != request["contract_changes"]["entries_sha256"]
        ):
            return _error("store_quote_conductor_draft_mismatch", run=run, status="conflict")
        action_name = _contract_action(operation)
        dry_contract = self._contract(
            action=action_name,
            quote_request_id=quote_request_id,
            expected_revision=expected_revision,
            idempotency_key=_dry_run_key(idempotency_key),
            correlation_id=correlation_id,
            changes=request["contract_changes"],
            dry_run=True,
        )
        if not dry_contract.get("ok"):
            return _error("store_quote_conductor_action_contract_blocked", run=run)
        dry_result = self._invoke_write(
            operation=operation,
            quote_request_id=quote_request_id,
            expected_revision=expected_revision,
            idempotency_key=_dry_run_key(idempotency_key),
            correlation_id=correlation_id,
            request=request,
            mode="dry_run",
        )
        proof = _dry_run_proof(dry_result)
        if proof is None:
            return self._failed_preflight(run, operation, dry_result, preview=preview)
        if preview:
            return _envelope(
                ok=True,
                status="planned",
                run=run,
                technical={
                    "contract_id": dry_contract.get("contract_id"),
                    "operation": operation,
                    "dry_run_receipt_sha256": _sha256(proof),
                },
            )
        apply_contract = self._contract(
            action=action_name,
            quote_request_id=quote_request_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            changes=request["contract_changes"],
            dry_run=False,
        )
        if not apply_contract.get("ok"):
            return _error("store_quote_conductor_action_contract_blocked", run=run)
        # A handoff or new evidence during the Store dry run changes only the Manager ledger.
        current = self._require_active_run(run_id, quote_request_id, int(run["state_version"]))
        if not current.get("ok"):
            return _error(str(current["error"]), status="conflict")
        applied = self._invoke_write(
            operation=operation,
            quote_request_id=quote_request_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            request=request,
            mode="apply",
            dry_run_proof=proof,
        )
        readback = self._read_snapshot(quote_request_id)
        if not readback["ok"]:
            return self._compensating(run, operation=operation, error_code="store_quote_conductor_readback_failed")
        after: QuoteEstimateSnapshot = readback["snapshot"]
        failure = self._write_verification_failure(run, operation, request, applied, before, after)
        if failure is not None:
            return failure
        return self._record_verified_write(run, operation, quote_request_id, after, request, apply_contract)

    def _failed_preflight(
        self, run: dict[str, Any], operation: str, dry_result: dict[str, Any], *, preview: bool
    ) -> dict[str, Any]:
        code = _http_quote_rejection(dry_result) or _result_error_code(
            dry_result, "store_quote_conductor_dry_run_failed"
        )
        if not preview and code in _QUOTE_REJECTIONS:
            return self._quote_rejection(run, operation=operation, code=code)
        stale_revision = code == "store_owner_expected_revision_stale" and dry_result.get("status") == "conflict"
        return _error(code, run=run, status="conflict" if stale_revision else "blocked")

    def _record_verified_write(
        self,
        run: dict[str, Any],
        operation: str,
        quote_request_id: str,
        after: QuoteEstimateSnapshot,
        request: dict[str, Any],
        apply_contract: dict[str, Any],
    ) -> dict[str, Any]:
        phase, technical = _post_write_state(operation, after, request)
        technical.update(
            {
                "contract_id": apply_contract.get("contract_id"),
                "request_fingerprint": _sha256(_canonical_json(request["contract_changes"])),
            }
        )
        if operation == "order" or phase == "decline_published":
            technical["verification"] = _technical_review(run, outcome=phase)
        checkpoint = self._checkpoint(run, phase=phase, expected_revision=after.updated_at, technical=technical)
        if not checkpoint.get("ok"):
            return self._compensating(run, operation=operation, error_code="store_quote_conductor_checkpoint_failed")
        current = self._get_run(int(run["id"]), quote_request_id)
        if not current.get("ok"):
            return self._compensating(run, operation=operation, error_code="store_quote_conductor_checkpoint_failed")
        if current["state_version"] != checkpoint["state_version"]:
            result = _error("workflow_state_conflict", run=current, status="conflict")
        elif phase == "decline_published":
            result = self._complete_from_run(current, phase=phase)
        else:
            result = _envelope(ok=True, status="executing", run=current)
        # Store was independently verified even if the local workflow changed later.
        result["summary"].update(operation=operation, readback_verified=True, revision_sha256=_sha256(after.updated_at))
        result["verification"]["readback_verified"] = True
        return result

    def _write_verification_failure(
        self,
        run: dict[str, Any],
        operation: str,
        request: dict[str, Any],
        applied: dict[str, Any],
        before: QuoteEstimateSnapshot,
        after: QuoteEstimateSnapshot,
    ) -> dict[str, Any] | None:
        apply_error = None
        if not applied.get("ok"):
            if not _apply_outcome_uncertain(applied):
                apply_error = _result_error_code(applied, "store_quote_conductor_apply_failed")
            rejection = _http_quote_rejection(applied) or apply_error
            if rejection is not None and rejection in _QUOTE_REJECTIONS and after == before:
                return self._quote_rejection(run, operation=operation, code=rejection)
        # Store advances the draft revision even when all visible lines stay the same.
        unchanged_draft = operation == "draft" and apply_error is None and before.updated_at == after.updated_at
        if unchanged_draft or not _write_readback_matches(operation, before, after, request):
            return self._compensating(run, operation=operation, error_code="store_quote_conductor_readback_mismatch")
        return _error(apply_error, run=run) if apply_error else None

    def _quote_rejection(self, run: dict[str, Any], *, operation: str, code: str) -> dict[str, Any]:
        if operation == "draft" and code in _STALE_EVIDENCE_ERRORS:
            checkpoint = self._checkpoint(
                run,
                phase="revision_needed",
                technical={"evidence_hash": None, "entries_hash": None, "counts": None},
            )
            current = self._get_run(int(run["id"]), None)
            if current.get("ok"):
                run = current
            if not checkpoint.get("ok"):
                code = str(checkpoint.get("error") or "store_quote_conductor_checkpoint_failed")
        return _error(code, run=run, status="conflict")

    def _invoke_write(
        self,
        *,
        operation: str,
        quote_request_id: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        request: dict[str, Any],
        mode: str,
        dry_run_proof: str | None = None,
    ) -> dict[str, Any]:
        if operation == "draft":
            return self.gateway.replace_estimate_draft(
                quote_request_id=quote_request_id,
                entries=request["entries"],
                coverage=request["coverage"],
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                mode=mode,
                dry_run_proof=dry_run_proof,
            )
        if operation == "publish":
            return self.gateway.submit_estimate(
                quote_request_id=quote_request_id,
                customer_response=request["customer_response"],
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                mode=mode,
                dry_run_proof=dry_run_proof,
            )
        if operation == "reopen":
            return self.gateway.reopen_estimate(
                quote_request_id=quote_request_id,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                mode=mode,
                dry_run_proof=dry_run_proof,
            )
        return self.gateway.confirm_estimate_order_from_telegram(
            quote_request_id=quote_request_id,
            published_snapshot_hash=request["published_snapshot_hash"],
            consent_context_hash=request["consent_context_hash"],
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            mode=mode,
            dry_run_proof=dry_run_proof,
        )

    def _contract(
        self,
        *,
        action: str,
        quote_request_id: str,
        expected_revision: str,
        idempotency_key: str,
        correlation_id: str,
        changes: dict[str, Any],
        dry_run: bool,
    ) -> dict[str, Any]:
        return prepare_action_contract(
            domain="store_quote_conductor",
            action=action,
            target_id=quote_request_id,
            planned_changes=changes,
            owner_intent=f"store_quote_conductor_{action}",
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            dry_run=dry_run,
        )

    def _handoff(
        self,
        *,
        run_id: int | None,
        quote_request_id: str,
        expected_state_version: int | None,
        reason: str,
    ) -> dict[str, Any]:
        run = self._require_active_run(run_id, quote_request_id, expected_state_version)
        if not run.get("ok"):
            return _error(str(run.get("error")))
        return self._handoff_from_run(run, reason=reason)

    def _handoff_from_run(self, run: dict[str, Any], *, reason: str) -> dict[str, Any]:
        checkpoint = self._checkpoint(
            run,
            phase="handoff",
            technical={
                "error_code": reason,
                "verification": _technical_review(run, outcome="handoff", failure_class=reason),
            },
        )
        if not checkpoint.get("ok"):
            return _completion_error(checkpoint)
        return self._complete_from_run({**run, **checkpoint}, phase="handoff", reason=reason)

    def _decline(
        self,
        *,
        run_id: int | None,
        quote_request_id: str,
        expected_state_version: int | None,
    ) -> dict[str, Any]:
        run = self._require_active_run(run_id, quote_request_id, expected_state_version)
        if not run.get("ok"):
            return _error(str(run.get("error")))
        if _phase(run) not in {"new", "revision_needed", "evidence_ready", "draft_saved"}:
            return _error("store_quote_conductor_decline_phase_invalid", run=run, status="conflict")
        return self._complete_from_run(run, phase="declined")

    def _complete_from_run(
        self,
        run: dict[str, Any],
        *,
        phase: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        current = run
        if current["status"] == "planned":
            executing = self._ensure_executing(current)
            if not executing.get("ok"):
                return _completion_error(executing)
            current = executing["run"]
        # Publication and handoff already saved their review with the phase.
        if _phase(current) != phase:
            checkpoint = self._checkpoint(
                current, phase=phase, technical={"verification": _technical_review(current, outcome=phase)}
            )
            if not checkpoint.get("ok"):
                return _completion_error(checkpoint)
            current = {**current, **checkpoint}
        # Only our receipts authorize the next transition. A concurrent handoff
        # may have completed this run since the last write.
        if current["status"] == "executing":
            verifying = self.store.transition_store_quote_conductor_run(
                int(current["id"]),
                status="verifying",
                message="verify store_quote_conductor",
                expected_state_version=int(current["state_version"]),
            )
            if not verifying.get("ok"):
                return _completion_error(verifying)
            current = {**current, **verifying}
        completed = self.store.transition_store_quote_conductor_run(
            int(current["id"]),
            status="completed",
            message="completed store_quote_conductor",
            summary=STORE_QUOTE_CONDUCTOR_LEDGER_WORKFLOW_ID,
            verification={"workflow_completed": True},
            expected_state_version=int(current["state_version"]),
        )
        if not completed.get("ok"):
            return _completion_error(completed)
        final_run = self._get_run(int(current["id"]), None)
        return _envelope(
            ok=True,
            status=phase,
            run=final_run if final_run.get("ok") else {**current, **completed},
            technical={"error_code": reason} if reason else None,
        )

    def _compensating(self, run: dict[str, Any], *, operation: str, error_code: str) -> dict[str, Any]:
        checkpoint = self._checkpoint(
            run,
            phase="compensating",
            technical={
                "error_code": error_code,
                "verification": _technical_review(run, outcome="compensating", failure_class=error_code),
            },
        )
        current = self._get_run(int(run["id"]), None)
        if current.get("ok") and str(current.get("status")) == "executing":
            self.store.transition_store_quote_conductor_run(
                int(current["id"]),
                status="compensating",
                message="verification failed after executor applied store_quote_conductor",
                verification={"executor_ok": True, "passed": False},
                expected_state_version=int(current["state_version"]),
            )
            current = self._get_run(int(run["id"]), None)
        return _envelope(
            ok=False,
            status="compensating",
            run=current if current.get("ok") else run,
            technical={
                "operation": operation,
                "error_code": error_code,
                "checkpoint_recorded": bool(checkpoint.get("ok")),
            },
            warnings=[error_code],
        )

    def _read_snapshot(self, quote_request_id: str) -> dict[str, Any]:
        try:
            result = self.gateway.get_estimate_draft(quote_request_id=quote_request_id)
        except (OSError, TypeError, ValueError):
            return {"ok": False, "error_code": "store_quote_conductor_estimate_read_failed"}
        if not result.get("ok"):
            return {"ok": False, "error_code": _result_error_code(result, "store_quote_conductor_estimate_read_failed")}
        try:
            snapshot = _snapshot_from_data(result.get("data"), quote_request_id=quote_request_id)
        except (TypeError, ValueError):
            return {"ok": False, "error_code": "store_quote_conductor_estimate_snapshot_invalid"}
        return {"ok": True, "snapshot": snapshot}

    def _require_active_run(
        self,
        run_id: int | None,
        quote_request_id: str,
        expected_state_version: int | None,
    ) -> dict[str, Any]:
        run = self._get_run(run_id, quote_request_id)
        if not run.get("ok"):
            return run
        if str(run.get("status") or "") not in ACTIVE_WORKFLOW_STATES:
            return {"ok": False, "error": "store_quote_conductor_workflow_terminal"}
        if expected_state_version is None or int(expected_state_version) != int(run["state_version"]):
            return {
                "ok": False,
                "error": "workflow_state_conflict",
                "current_state_version": int(run["state_version"]),
            }
        return run

    def _get_run(self, run_id: int | None, quote_request_id: str | None) -> dict[str, Any]:
        if type(run_id) is not int or run_id <= 0:
            return {"ok": False, "error": "store_quote_conductor_run_id_required"}
        result = self.store.get_manager_run(run_id, include_events=False, include_external_steps=True)
        if not result.get("ok"):
            return {"ok": False, "error": "store_quote_conductor_run_not_found"}
        item = _mapping(result.get("item"))
        if (
            str(item.get("workflow_id") or "") != STORE_QUOTE_CONDUCTOR_LEDGER_WORKFLOW_ID
            or str(item.get("intent") or "") != STORE_QUOTE_CONDUCTOR_LEDGER_INTENT
            or str(_mapping(item.get("scope")).get("operation") or "") != STORE_QUOTE_CONDUCTOR_LEDGER_OPERATION
        ):
            return {"ok": False, "error": "store_quote_conductor_run_binding_invalid"}
        if quote_request_id is not None and (
            not _safe_quote_identifier(quote_request_id)
            or _quote_ref_sha256(quote_request_id) != str(_mapping(item.get("scope")).get("target_ref_sha256") or "")
        ):
            return {"ok": False, "error": "store_quote_conductor_target_mismatch"}
        return {"ok": True, **item}

    def _run_from_started(self, started: dict[str, Any]) -> dict[str, Any] | None:
        run_id = started.get("id")
        if type(run_id) is not int:
            return None
        result = self._get_run(run_id, None)
        return result if result.get("ok") else None

    def _ensure_executing(self, run: dict[str, Any]) -> dict[str, Any]:
        status = str(run.get("status") or "")
        if status == "executing":
            return {"ok": True, "run": run}
        if status == "planned":
            transitioned = self.store.transition_store_quote_conductor_run(
                int(run["id"]),
                status="executing",
                message="execute store_quote_conductor",
                expected_state_version=int(run["state_version"]),
            )
        else:
            return {"ok": False, "error": "store_quote_conductor_not_resumable"}
        if not transitioned.get("ok"):
            return {"ok": False, "error": str(transitioned.get("error") or "store_quote_conductor_resume_failed")}
        # Keep the revision we acquired. A fresh read could pick up another session's evidence.
        current = {**run, "status": transitioned["status"], "state_version": transitioned["state_version"]}
        return {"ok": True, "run": current}

    def _checkpoint(
        self,
        run: dict[str, Any],
        *,
        phase: str,
        expected_revision: str | None = None,
        technical: dict[str, Any],
    ) -> dict[str, Any]:
        revision_sha256 = (
            _sha256(expected_revision)
            if expected_revision is not None
            else _checkpoint_value(run, "expected_revision_sha256")
        )
        if phase not in STORE_QUOTE_CONDUCTOR_PHASES or _HASH.fullmatch(revision_sha256) is None:
            return {"ok": False, "error": "store_quote_conductor_checkpoint_invalid"}
        checkpoint = {
            key: value
            for key, value in _mapping(run.get("checkpoint")).items()
            if key
            in {
                "counts",
                "entries_hash",
                "evidence_hash",
                "published_snapshot_hash",
                "quote_snapshot_hash",
                "request_fingerprint",
                "snapshot_at",
                "verification",
            }
        }
        checkpoint.update(
            {
                "operation": STORE_QUOTE_CONDUCTOR_LEDGER_OPERATION,
                "phase": phase,
                "expected_revision_sha256": revision_sha256,
                "target_ref_sha256": _mapping(run.get("scope")).get("target_ref_sha256"),
            }
        )
        for key, value in technical.items():
            # Empty identifiers are not safe ledger values.  They represent a
            # deliberate removal (for example published snapshot on reopen),
            # not a customer-visible value.
            if value is None or value == "":
                checkpoint.pop(key, None)
            elif key == "counts" and isinstance(value, dict):
                # Counts describe independent aggregate dimensions.  A saved
                # quote replaces entries/coverage but must not erase the
                # already-verified number of alternatives used for the safe
                # recommendation review.
                checkpoint[key] = {**_mapping(checkpoint.get(key)), **value}
            else:
                checkpoint[key] = value
        return self.store.checkpoint_store_quote_conductor_run(
            int(run["id"]),
            checkpoint=checkpoint,
            message="verify store_quote_conductor",
            expected_state_version=int(run["state_version"]),
        )


def assess_quote_evidence(evidence: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a compact factual review without prescribing the recommendation."""

    value = _mapping(evidence)
    if type(value.get("offer_count")) is int and value == {"offer_count": 0, "recommendation_basis": "no_offer"}:
        return {"ok": True, "evidence_hash": _sha256(_canonical_json(value)), "offer_count": 0}
    allowed = set(_EVIDENCE_FLAGS) | {"offer_count", "handoff_reasons", "recommendation_basis"}
    if set(value).difference(allowed):
        return {"ok": False, "error_code": "store_quote_conductor_evidence_fields_invalid"}
    missing = sorted(flag for flag in _EVIDENCE_FLAGS if value.get(flag) is not True)
    offer_count = value.get("offer_count")
    if type(offer_count) is not int or not 1 <= offer_count <= 50:
        missing.append("offer_count")
    reasons = value.get("handoff_reasons", [])
    if not isinstance(reasons, list) or any(_EVIDENCE_LABEL.fullmatch(str(reason)) is None for reason in reasons):
        missing.append("handoff_reasons")
    elif reasons:
        missing.extend(f"handoff:{reason}" for reason in reasons)
    if missing:
        return {
            "ok": False,
            "error_code": "store_quote_conductor_evidence_incomplete",
            "blockers": sorted(set(missing)),
        }
    canonical = {key: value.get(key) for key in sorted(allowed)}
    return {"ok": True, "evidence_hash": _sha256(_canonical_json(canonical)), "offer_count": offer_count}


def _technical_review(
    run: dict[str, Any],
    *,
    outcome: str,
    failure_class: str = "",
) -> dict[str, Any]:
    """Return an aggregate-only workflow review; it never changes rules itself."""

    counts = _mapping(_mapping(run.get("checkpoint")).get("counts"))
    return {
        "route_version": STORE_QUOTE_CONDUCTOR_FORMAT,
        "outcome": outcome,
        "failure_class": failure_class or "none",
        "offers": int(counts.get("offers") or 0),
        "entries": int(counts.get("entries") or 0),
        "coverage": int(counts.get("coverage") or 0),
    }


def _draft_comment_html(value: Any) -> str:
    """Encode text and only the lossless formatting supported by Store."""
    if not isinstance(value, str) or len(value) > 10_000:
        raise ValueError("invalid comment")
    parts = re.split(r"(</?(?:b|strong|i|em|u|p|div)>|<(?:br|hr)\s*/?>)", value, flags=re.IGNORECASE | re.ASCII)
    aliases = {"b": "strong", "i": "em", "div": "p"}
    for index, part in enumerate(parts):
        if index % 2:
            name = part.strip("<>/ ").strip().lower()
            prefix = "/" if part.startswith("</") else ""
            parts[index] = f"<{prefix}{aliases.get(name, name)}>"
        else:
            if re.search(r"<[/!?a-zA-Z]", part):
                # Refuse to drop a link, an attribute or other unsupported markup.
                raise ValueError("unsupported comment markup")
            parts[index] = html.escape(html.unescape(part))
    rendered = "".join(parts).strip()
    if len(rendered) > 10_000:
        raise ValueError("encoded comment too long")
    return rendered


def _prepare_draft_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Use the exact same values for preflight, apply and the expected readback."""
    if entry.get("type") == "comment":
        return {**entry, "html": _draft_comment_html(entry.get("html", ""))}
    if entry.get("type") != "position":
        raise ValueError("unknown draft entry")
    if any(not str(entry.get(key) or "").strip() for key in ("name", "manufacturer", "catalogNumber", "delivery")):
        raise ValueError("blank position field")
    if not re.fullmatch(r"[0-9]{1,50}", str(entry.get("quantity")).strip()):
        raise ValueError("invalid quantity")
    prepared = dict(entry)
    for key in ("cost", "confirmedPurchasePrice"):
        if key == "confirmedPurchasePrice" and entry.get(key) is None:
            continue
        amount = re.fullmatch(r"([0-9]{1,100})([.][0-9]{1,2})?", str(entry.get(key)).strip())
        if not amount:
            raise ValueError("invalid amount")
        prepared[key] = str(int(amount[1])) + (amount[2] or "")
    return prepared


def _write_request(
    *,
    operation: str,
    entries: list[dict[str, Any]] | None,
    coverage: list[dict[str, Any]] | None,
    customer_response: str,
    consent_context_hash: str,
    published_snapshot_hash: str,
    checkpoint: Any,
) -> dict[str, Any]:
    saved = _mapping(checkpoint)
    if operation == "draft":
        if (
            entries is None
            or coverage is None
            or (entries != [] and not _valid_estimate_rows(entries))
            or not _valid_estimate_rows(coverage)
        ):
            return {"ok": False, "error_code": "store_quote_conductor_estimate_draft_invalid"}
        no_offer = _mapping(saved.get("counts")).get("offers") == 0
        if entries and not any(row.get("type") == "position" for row in entries):
            return {"ok": False, "error_code": "store_quote_conductor_estimate_draft_invalid"}
        if no_offer != (entries == []) or (
            no_offer
            and not all(
                row.get("state") == "DECLINED"
                and isinstance(row.get("clientReason"), str)
                and row["clientReason"].strip()
                and row.get("requestItemId")
                for row in coverage
            )
        ):
            return {"ok": False, "error_code": "store_quote_conductor_estimate_draft_invalid"}
        if any(row.get("type") == "position" and not str(row.get("sourcingProof") or "").strip() for row in entries):
            return {"ok": False, "error_code": "store_quote_conductor_sourcing_proof_required"}
        evidence_hash = str(saved.get("evidence_hash") or "")
        if _HASH.fullmatch(evidence_hash) is None:
            return {"ok": False, "error_code": "store_quote_conductor_evidence_required"}
        try:
            entries = [_prepare_draft_entry(row) for row in entries]
        except ValueError:
            return {"ok": False, "error_code": "store_quote_conductor_estimate_draft_invalid"}
        entries_hash = _estimate_entries_contract_hash(entries)
        coverage_hash = _estimate_coverage_contract_hash(coverage)
        return {
            "ok": True,
            "entries": entries,
            "coverage": coverage,
            "contract_changes": {
                "entries_count": len(entries),
                "entries_sha256": entries_hash,
                "coverage_count": len(coverage),
                "coverage_sha256": coverage_hash,
                "evidence_sha256": evidence_hash,
                "provenance": "AUTOSTOP_MANAGER",
            },
        }
    if operation == "publish":
        entries_hash = str(saved.get("entries_hash") or "")
        if _HASH.fullmatch(entries_hash) is None or not _valid_customer_response(customer_response):
            return {"ok": False, "error_code": "store_quote_conductor_publish_input_invalid"}
        return {
            "ok": True,
            "customer_response": customer_response,
            "contract_changes": {
                "entries_count": int(_mapping(saved.get("counts")).get("entries", 1)),
                "entries_sha256": entries_hash,
                "customer_response_sha256": _sha256(customer_response),
                "provenance": "AUTOSTOP_MANAGER",
            },
        }
    if operation == "reopen":
        snapshot_hash = str(saved.get("published_snapshot_hash") or "")
        if _HASH.fullmatch(snapshot_hash) is None:
            return {"ok": False, "error_code": "store_quote_conductor_published_snapshot_required"}
        return {"ok": True, "contract_changes": {"published_snapshot_sha256": snapshot_hash}}
    snapshot_hash = str(published_snapshot_hash or "")
    saved_snapshot = str(saved.get("published_snapshot_hash") or "")
    if not _valid_hash_match(snapshot_hash, saved_snapshot) or _HASH.fullmatch(str(consent_context_hash or "")) is None:
        return {"ok": False, "error_code": "store_quote_conductor_consent_binding_invalid"}
    return {
        "ok": True,
        "published_snapshot_hash": snapshot_hash,
        "consent_context_hash": consent_context_hash,
        "contract_changes": {
            "published_snapshot_sha256": snapshot_hash,
            "consent_context_sha256": consent_context_hash,
        },
    }


def _snapshot_from_data(value: Any, *, quote_request_id: str) -> QuoteEstimateSnapshot:
    payload = _mapping(value)
    if str(payload.get("quoteRequestId") or "") != quote_request_id:
        raise ValueError("quote binding")
    # Store's owner estimate contract exposes an opaque `revision` token.  An
    # earlier implementation named the same field `updatedAt`; accepting it
    # as a read-only compatibility fallback avoids guessing a stale timestamp
    # while deployments converge on the new OpenAPI schema.
    updated_at = str(payload.get("revision") or payload.get("updatedAt") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    if not updated_at or not status or type(payload.get("hasQuoteOffers")) is not bool:
        raise ValueError("required snapshot fields")
    estimate = payload.get("estimate")
    if estimate is None:
        return QuoteEstimateSnapshot(
            updated_at=updated_at,
            status=status,
            provenance=None,
            entries_hash="",
            entries_count=0,
            coverage_hash="",
            coverage_count=0,
            warranty_present=False,
            published_snapshot_hash=None,
            has_quote_offers=bool(payload["hasQuoteOffers"]),
            converted_order_ref_sha256=_optional_ref_hash(payload.get("convertedOrderId")),
        )
    estimate_data = _mapping(estimate)
    entries = estimate_data.get("entries")
    coverage = estimate_data.get("coverage")
    provenance = str(estimate_data.get("provenance") or "").strip() or None
    if (
        provenance not in {"MANUAL", "AUTOSTOP_MANAGER"}
        or not isinstance(entries, list)
        or not isinstance(coverage, list)
    ):
        raise ValueError("estimate fields")
    snapshot_hash = str(estimate_data.get("publishedSnapshotHash") or "").strip() or None
    if snapshot_hash is not None and _HASH.fullmatch(snapshot_hash) is None:
        raise ValueError("published snapshot hash")
    response_hash = estimate_data.get("publishedResponseHash")
    if response_hash is not None and (not isinstance(response_hash, str) or _HASH.fullmatch(response_hash) is None):
        raise ValueError("published response hash")
    return QuoteEstimateSnapshot(
        updated_at=updated_at,
        status=status,
        provenance=provenance,
        entries_hash=_estimate_entries_contract_hash(entries),
        entries_count=len(entries),
        has_positions=any(_mapping(row).get("type") == "position" for row in entries),
        coverage_hash=_estimate_coverage_contract_hash(coverage),
        coverage_count=len(coverage),
        warranty_present=_published_warranty_present(entries),
        published_snapshot_hash=snapshot_hash,
        has_quote_offers=bool(payload["hasQuoteOffers"]),
        converted_order_ref_sha256=_optional_ref_hash(payload.get("convertedOrderId")),
        published_response_hash=response_hash,
        order_under_review=payload.get("convertedOrderStatus") == "UNDER_REVIEW",
    )


def _write_readback_matches(
    operation: str, before: QuoteEstimateSnapshot, snapshot: QuoteEstimateSnapshot, request: dict[str, Any]
) -> bool:
    if snapshot.has_quote_offers or (operation != "order" and snapshot.converted_order_ref_sha256 is not None):
        return False
    if operation != "draft" and (
        snapshot.entries_hash != before.entries_hash
        or snapshot.coverage_hash != before.coverage_hash
        or snapshot.provenance != before.provenance
    ):
        return False
    if operation == "draft":
        changes = _mapping(request.get("contract_changes"))
        return (
            snapshot.provenance == "AUTOSTOP_MANAGER"
            and snapshot.status == "WAITING_FOR_QUOTE"
            and snapshot.published_snapshot_hash is None
            and snapshot.entries_hash == changes.get("entries_sha256")
            and snapshot.coverage_hash == changes.get("coverage_sha256")
        )
    if operation == "publish":
        changes = _mapping(request.get("contract_changes"))
        # Store trims the published text. The request and its contract hash retain the original.
        expected_response_hash = _sha256(request["customer_response"].strip())
        return (
            snapshot.provenance == "AUTOSTOP_MANAGER"
            and snapshot.entries_hash == changes.get("entries_sha256")
            and _valid_hash_match(snapshot.published_response_hash, expected_response_hash)
            and _HASH.fullmatch(str(snapshot.published_snapshot_hash or "")) is not None
            and (
                snapshot.status == "DECLINED"
                and snapshot.coverage_count > 0
                and snapshot.entries_hash == _estimate_entries_contract_hash([])
                if changes.get("entries_count") == 0
                else snapshot.warranty_present and snapshot.status == "WAITING_FOR_APPROVAL"
            )
        )
    if operation == "reopen":
        return snapshot.published_snapshot_hash is None and snapshot.status == "WAITING_FOR_QUOTE"
    return (
        snapshot.converted_order_ref_sha256 is not None
        and snapshot.published_snapshot_hash == request.get("published_snapshot_hash")
        and snapshot.status in {"APPROVED", "ORDERED", "WAITING_FOR_PAYMENT"}
    )


def _post_write_state(
    operation: str,
    snapshot: QuoteEstimateSnapshot,
    request: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    if operation == "draft":
        changes = _mapping(request.get("contract_changes"))
        return (
            "draft_saved",
            {
                "entries_hash": changes["entries_sha256"],
                "counts": {"entries": changes["entries_count"], "coverage": changes["coverage_count"]},
            },
        )
    if operation == "publish":
        return ("decline_published" if snapshot.status == "DECLINED" else "published"), {
            "published_snapshot_hash": str(snapshot.published_snapshot_hash)
        }
    if operation == "reopen":
        return "revision_needed", {"published_snapshot_hash": ""}
    return ("order_under_review" if snapshot.order_under_review else "order_created"), {
        "quote_snapshot_hash": str(snapshot.published_snapshot_hash)
    }


def _write_phase_error(operation: str, phase: str) -> str | None:
    allowed = {
        "draft": {"evidence_ready"},
        "publish": {"draft_saved"},
        "reopen": {"published", "revision_needed"},
        "order": {"published"},
    }
    return None if phase in allowed[operation] else f"store_quote_conductor_{operation}_phase_invalid"


def _contract_action(operation: str) -> str:
    return {
        "draft": "replace_estimate_draft",
        "publish": "submit_estimate",
        "reopen": "reopen_estimate",
        "order": "confirm_estimate_order_from_telegram",
    }[operation]


def _snapshot_handoff_reason(snapshot: QuoteEstimateSnapshot) -> str | None:
    if snapshot.has_quote_offers:
        return "quote_offer_conflict"
    if snapshot.provenance == "MANUAL":
        return "manual_estimate"
    return None


def _run_identifiers_invalid(quote_request_id: str, idempotency_key: str, correlation_id: str) -> str | None:
    if not _safe_quote_identifier(quote_request_id):
        return "store_quote_conductor_quote_id_invalid"
    if _IDENTIFIER.fullmatch(str(idempotency_key or "").strip()) is None:
        return "store_quote_conductor_idempotency_key_invalid"
    if _IDENTIFIER.fullmatch(str(correlation_id or "").strip()) is None:
        return "store_quote_conductor_correlation_id_invalid"
    return None


def _safe_quote_identifier(value: str) -> bool:
    normalized = str(value or "").strip()
    return (
        bool(normalized)
        and len(normalized) <= 160
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", normalized) is not None
    )


def _valid_estimate_rows(value: Any) -> bool:
    return isinstance(value, list) and 1 <= len(value) <= 50 and all(isinstance(item, dict) for item in value)


def _valid_customer_response(value: str) -> bool:
    return isinstance(value, str) and len(value) <= 500 and bool(value.strip())


def _phase(run: dict[str, Any]) -> str:
    value = str(_mapping(run.get("checkpoint")).get("phase") or "new")
    return value if value in STORE_QUOTE_CONDUCTOR_PHASES else "new"


def _checkpoint_value(run: dict[str, Any], key: str) -> str:
    return str(_mapping(run.get("checkpoint")).get(key) or "")


def _valid_hash_match(value: str | None, expected: str) -> bool:
    return _HASH.fullmatch(str(value or "")) is not None and str(value) == str(expected)


def _dry_run_key(value: str) -> str:
    normalized = str(value or "").strip()
    candidate = f"{normalized}.dry"
    return candidate if _IDENTIFIER.fullmatch(candidate) is not None else f"quote-dry-{_sha256(normalized)[:32]}"


def _dry_run_proof(result: dict[str, Any]) -> str | None:
    proof = str(_mapping(result.get("summary")).get("dry_run_proof") or "")
    return proof if _HASH.fullmatch(proof) is not None else None


def _apply_outcome_uncertain(result: dict[str, Any]) -> bool:
    return _mapping(result.get("meta")).get("outcome_uncertain") is True


def _http_quote_rejection(result: dict[str, Any]) -> str | None:
    error_code = _mapping(result.get("error")).get("code")
    if error_code in ("store_owner_outcome_uncertain", "store_owner_http_rejected"):
        code = _mapping(result.get("meta")).get("http_error_code")
        if isinstance(code, str) and code in _QUOTE_REJECTIONS:
            return code
    return None


def _result_error_code(result: dict[str, Any], fallback: str) -> str:
    error = _mapping(result.get("error"))
    code = str(
        result.get("error_code") or error.get("code") or _mapping(result.get("summary")).get("error_code") or fallback
    )
    return code if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:-]{0,119}", code) is not None else fallback


def _quote_ref_sha256(quote_request_id: str) -> str:
    return _sha256(f"store-quote-conductor-v1\0{quote_request_id}")


def _optional_ref_hash(value: Any) -> str | None:
    normalized = str(value or "").strip()
    return _sha256(f"store-ref-v1\0{normalized}") if normalized else None


def _sha256(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _estimate_entries_contract_hash(entries: Any) -> str:
    """Hash the Store-owned, customer-visible estimate core.

    The owner API deliberately canonicalizes positional values before saving
    them: quantities become text, a missing warranty becomes an empty string,
    and publication later fills the warranty from system settings.  The
    conductor must bind the part/price/delivery content without mistaking that
    Store-owned formatting and warranty injection for a different quote.
    """

    normalized: list[Any] = []
    for raw in entries if isinstance(entries, list) else []:
        if not isinstance(raw, dict):
            normalized.append(raw)
            continue
        entry_type = str(raw.get("type") or "")
        if entry_type == "position":
            source = str(raw.get("source") or "original_request").strip()
            position: dict[str, Any] = {
                "type": "position",
                "name": str(raw.get("name") or ""),
                "catalogNumber": str(raw.get("catalogNumber") or ""),
                "manufacturer": str(raw.get("manufacturer") or ""),
                "quantity": _estimate_quantity_text(raw.get("quantity")),
                "delivery": str(raw.get("delivery") or ""),
                "cost": str(raw.get("cost") or ""),
                # Store owns this field.  Its specific published value is
                # checked separately after submit, rather than being allowed
                # to invalidate the part/price binding below.
                "warranty": "",
                "source": source,
            }
            proof = raw.get("sourcingProof")
            if proof is not None:
                position["sourcingProof"] = proof
            deadline = raw.get("deliveryValidUntil")
            if deadline is not None and (proof is None or proof == "other"):
                # Both the input and the Store's UTC readback bind the same instant.
                try:
                    parsed_deadline = datetime.fromisoformat(deadline)
                    if parsed_deadline.utcoffset() is not None:
                        deadline = parsed_deadline.astimezone(UTC).isoformat()
                except (TypeError, ValueError, OverflowError):
                    pass  # The Store validates request fields before accepting the draft.
                position["deliveryValidUntil"] = deadline
            if source == "conversation_added":
                position["conversationContextHash"] = str(raw.get("conversationContextHash") or "").strip().casefold()
            else:
                position["requestItemId"] = str(raw.get("requestItemId") or "").strip()
            normalized.append(position)
            continue
        if entry_type == "comment":
            # Store rebuilds a declined-position notice from coverage.  It is
            # not author-controlled quote content and must not multiply or
            # change the contract hash on a full readback -> replace roundtrip.
            if str(raw.get("coverageRequestItemId") or "").strip():
                continue
            normalized.append({"type": "comment", "html": str(raw.get("html") or "")})
            continue
        normalized.append(dict(raw))
    return _sha256(_canonical_json(normalized))


def _estimate_coverage_contract_hash(coverage: Any) -> str:
    """Hash coverage independent of Store's stable source-item ordering."""

    normalized: list[Any] = []
    for raw in coverage if isinstance(coverage, list) else []:
        if not isinstance(raw, dict):
            normalized.append(raw)
            continue
        state = str(raw.get("state") or "").strip().upper()
        item: dict[str, Any] = {
            "requestItemId": str(raw.get("requestItemId") or "").strip(),
            "state": state,
            # The owner read model always emits null for an OFFERED item.
            "clientReason": (str(raw.get("clientReason") or "").strip() if state == "DECLINED" else None),
        }
        normalized.append(item)
    normalized.sort(
        key=lambda item: (
            str(item.get("requestItemId") or "") if isinstance(item, dict) else "",
            _canonical_json(item),
        )
    )
    return _sha256(_canonical_json(normalized))


def _estimate_quantity_text(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return str(int(raw))
    except (TypeError, ValueError):
        return raw


def _published_warranty_present(entries: Any) -> bool:
    if not isinstance(entries, list):
        return False
    positions = [item for item in entries if isinstance(item, dict) and item.get("type") == "position"]
    return bool(positions) and all(bool(str(item.get("warranty") or "").strip()) for item in positions)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _owner_error(code: str) -> dict[str, Any]:
    return {
        "ok": False,
        "format": "autostop_store_owner_api_v1",
        "status": "blocked",
        "error": {"code": code},
        "summary": {"error_code": code},
        "data_included": False,
    }


def _price_preview(evidence: dict[str, Any] | None) -> dict[str, Any]:
    """F4 per unit in RUB. Return an exact ratio without picking a rounding rule."""
    fields = ("purchase", "delivery", "expenses")
    if not isinstance(evidence, dict) or set(evidence) != set(fields):
        return _error("store_quote_price_inputs_required")
    cost = 0
    for key in fields:
        value = evidence[key]
        if not isinstance(value, (int, str)) or isinstance(value, bool):
            return _error("store_quote_price_input_invalid")
        if isinstance(value, int) and not 0 <= value < 10**10:
            return _error("store_quote_price_input_invalid")
        match = re.fullmatch(r"([0-9]{1,10})(?:[.]([0-9]{1,2}))?", str(value))
        if not match:
            return _error("store_quote_price_input_invalid")
        amount = int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))
        if key == "purchase" and amount == 0:
            return _error("store_quote_price_input_invalid")
        cost += amount
    lower, remainder = divmod(cost * 10, 7)
    return agent_envelope(
        ok=True,
        status="dry_run",
        summary={
            "currency": "RUB",
            "unit_cost_kopecks": cost,
            "margin_percent": 30,
            "price_kopecks": lower if not remainder else None,
            "lower_kopecks": lower,
            "upper_kopecks": lower + bool(remainder),
            "rounding_required": bool(remainder),
        },
        warnings=["rounding_required"] if remainder else [],
        next_actions=[],
    )


def _completion_error(receipt: dict[str, Any]) -> dict[str, Any]:
    code = str(receipt.get("error") or "store_quote_conductor_completion_failed")
    return _error(code, status="conflict" if code == "workflow_state_conflict" else "blocked")


def _error(
    code: str,
    *,
    run: dict[str, Any] | None = None,
    status: str = "blocked",
) -> dict[str, Any]:
    return _envelope(
        ok=False,
        status=status,
        run=run,
        technical={"error_code": code},
        warnings=[code],
    )


def _envelope(
    *,
    ok: bool,
    status: str,
    run: dict[str, Any] | None,
    technical: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    item = _mapping(run)
    checkpoint = _mapping(item.get("checkpoint"))
    summary = {
        "workflow": STORE_QUOTE_CONDUCTOR_LEDGER_WORKFLOW_ID,
        "phase": _phase(item) if item else None,
        "state_version": item.get("state_version"),
        "workflow_status": item.get("status"),
        **(technical or {}),
    }
    review = _mapping(checkpoint.get("verification"))
    if review.get("route_version") == STORE_QUOTE_CONDUCTOR_FORMAT:
        summary["technical_review"] = review
    return agent_envelope(
        ok=ok,
        status=status,
        run_id=int(item["id"]) if type(item.get("id")) is int else None,
        summary=summary,
        warnings=warnings or [],
        next_actions=_next_actions(summary, status),
        meta={"conductor_format": STORE_QUOTE_CONDUCTOR_FORMAT},
    )


def _next_actions(summary: dict[str, Any], status: str) -> list[str]:
    phase = str(summary.get("phase") or "")
    error_code = summary.get("error_code")
    if phase == "handoff" or status == "handoff" or "compensating" in (status, phase, summary.get("workflow_status")):
        return ["human_review_required"]
    if error_code == "workflow_state_conflict":
        return []
    if error_code == QUOTE_SERVICE_WARRANTY_UNCONFIGURED:
        return ["human_review_required"]
    if error_code in _QUOTE_REJECTIONS:
        return ["reopen_estimate" if phase == "published" else "refresh_evidence_and_replace_estimate"]
    if phase in {"waiting_payment", "order_created", "order_under_review"}:
        return ["verify_exact_order_fulfillment_and_payment_status"]
    if phase == "declined":
        return ["local_closure_only_no_store_publication"]
    if phase == "revision_needed":
        return ["refresh_evidence_and_replace_estimate"]
    if phase == "evidence_ready":
        return ["save_estimate_draft"]
    if phase == "draft_saved":
        return ["publish_estimate"]
    if phase == "published":
        return ["continue_customer_dialogue_or_create_order_after_choice"]
    return []


__all__ = [
    "STORE_QUOTE_CONDUCTOR_FORMAT",
    "QuoteEstimateSnapshot",
    "StoreQuoteConductor",
    "StoreQuoteGateway",
    "StoreQuoteOwnerApi",
    "assess_quote_evidence",
]
