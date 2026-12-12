"""Keep Store I/O off the MCP loop without abandoning stateful operations."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import copy_context
from functools import partial, wraps
import inspect
import math
import os
import threading
import time
from typing import Any
from uuid import uuid4

from .agent_gateway import agent_envelope
from .bounded_http_read import TrackedTransportAdmission
from .listing_executor import BoundedListingExecutor, ListingExecutionError
from .store_api import STORE_SOURCING_ENTITY, store_transport_admission


STORE_READ_TOOLS = frozenset(
    {
        "store_runtime_status",
        "store_search",
        "store_entity_context",
        "download_store_quote_vin_photo",
        "get_store_analytics_report",
        "store_owner_capabilities",
    }
)
# These entry points can mutate Store or Manager state even in a nominally
# read/dry-run invocation. Keep their former single-loop serialization, while
# leaving independent reads available to inspect an uncertain write's outcome.
STORE_STATEFUL_TOOLS = frozenset(
    {"store_digest", "store_management_action", "store_owner_api", "store_quote_conductor"}
)
STORE_BLOCKING_TOOLS = STORE_READ_TOOLS | STORE_STATEFUL_TOOLS

_READ_EXECUTOR = BoundedListingExecutor(max_workers=2, max_waiting_calls=2, timeout_seconds=60)
_SOURCING_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=60)
_STATEFUL_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=2, timeout_seconds=90)
_ERROR_CODES = {
    "provider_busy": "store_executor_busy",
    "provider_wait_timeout": "store_executor_wait_timeout",
    "provider_executor_unavailable": "store_executor_unavailable",
    "provider_executor_draining": "store_executor_draining",
    "provider_execution_failed": "store_executor_failed",
}


class StoreWorkers:
    """One server's admission fence, adapter pools and nested HTTP cleanup."""

    def __init__(
        self,
        reads: BoundedListingExecutor | None = None,
        stateful: BoundedListingExecutor | None = None,
        transport: TrackedTransportAdmission | None = None,
    ) -> None:
        self.reads = reads or BoundedListingExecutor(max_workers=2, max_waiting_calls=2, timeout_seconds=60)
        self.sourcing = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=60)
        self.stateful = stateful or BoundedListingExecutor(max_workers=1, max_waiting_calls=2, timeout_seconds=90)
        self.transport = transport or TrackedTransportAdmission(3)
        self.sourcing_transport = TrackedTransportAdmission(1)
        self.instance_id = uuid4().hex
        self._draining = False
        self._lock = threading.Lock()

    def begin_drain(self) -> dict[str, Any]:
        with self._lock:
            self.reads.begin_drain()
            self.sourcing.begin_drain()
            self.stateful.begin_drain()
            self._draining = True
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            reads, stateful = self.reads.pending_count, self.stateful.pending_count
            sourcing = self.sourcing.pending_count
            # Accepted workflows still need transport admission for POST/readback.
            # Close each transport after its adapter gates are closed and empty.
            if self._draining and reads == stateful == 0:
                self.transport.begin_drain()
            if self._draining and sourcing == 0:
                self.sourcing_transport.begin_drain()
            transport = self.transport.pending_count + self.sourcing_transport.pending_count
            drained = self._draining and reads == sourcing == stateful == transport == 0
            return {
                "format": "store_worker_lifecycle_v1",
                "instance_id": self.instance_id,
                "pid": os.getpid(),
                "accepting": not self._draining,
                "status": "drained" if drained else "draining" if self._draining else "accepting",
                "drained": drained,
                "pending": {"read": reads + sourcing, "stateful": stateful, "transport": transport},
            }

    async def drain(self, timeout_seconds: float) -> dict[str, Any]:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds < 0
        ):
            raise ValueError("invalid_store_drain_timeout")
        deadline = time.monotonic() + timeout_seconds
        snapshot = self.begin_drain()
        while not snapshot["drained"] and time.monotonic() < deadline:
            await asyncio.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
            snapshot = self.status()
        return {
            **snapshot,
            "ok": snapshot["drained"],
            **({"error_code": "store_drain_timeout"} if not snapshot["drained"] else {}),
        }

    def close(self) -> None:
        """Release idle threads only after the pre-stop proof has succeeded."""
        if not self.begin_drain()["drained"]:
            raise RuntimeError("store_drain_incomplete")
        self.reads.close()
        self.sourcing.close()
        self.stateful.close()


def _execution_failure(tool_name: str, error: ListingExecutionError) -> dict[str, Any]:
    code = _ERROR_CODES[error.code]
    uncertain = tool_name in STORE_STATEFUL_TOOLS and error.adapter_started
    status = "compensating" if uncertain else "degraded"
    flags = {
        "stage": error.stage,
        "adapter_started": error.adapter_started,
        "adapter_may_continue": error.adapter_may_continue,
        "retry_attempted": False,
        "retryable": False,
    }
    meta: dict[str, Any] = {
        "source": "manager_mcp_executor",
        **flags,
        # Starting a workflow does not prove it reached HTTP dispatch. Neither
        # a timeout nor a completed worker proves a stateful effect did not run.
        "request_dispatched": None if error.adapter_started else False,
        "outcome_uncertain": uncertain,
    }
    if uncertain:
        meta.update(readback_required=True, readback_verified=False)
    if tool_name == "store_quote_conductor":
        return {
            **agent_envelope(
                ok=False,
                status=status,
                summary={"error_code": code},
                warnings=[code],
                next_actions=["verify_store_outcome_before_retry"] if uncertain else [],
                meta={"conductor_format": "store_quote_conductor_v1", **meta},
            ),
            **flags,
        }
    result: dict[str, Any] = {
        "ok": False,
        "format": "store_agent_v1",
        "status": status,
        "summary": {"error_code": code},
        "warnings": [code],
        "meta": meta,
        **flags,
    }
    if tool_name in {"store_owner_api", "store_owner_capabilities"}:
        result.update(format="autostop_store_owner_api_v1", error={"code": code}, data_included=False)
    elif tool_name == "get_store_analytics_report":
        result.update(format="store_analytics_report_v1", error={"code": code})
        meta.update(aggregatedOnly=True, rawEventsIncluded=False)
    else:
        result.update(items=[], changes=[], page={})
    return result


def offload_store(
    function: Callable[..., Any], tool_name: str, workers: StoreWorkers | None = None
) -> Callable[..., Any]:
    """Keep SDK validation/signatures and return completed domain results intact.

    BoundedListingExecutor retains admissions until the real worker finishes,
    including after caller cancellation. A cancelled queued job never invokes
    the function; an admitted workflow can finish its one write and readback.
    """

    search_signature = inspect.signature(function) if tool_name == "store_search" else None

    @wraps(function)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        entity = search_signature.bind(*args, **kwargs).arguments.get("entity") if search_signature else None
        sourcing = isinstance(entity, str) and entity.strip().casefold() == STORE_SOURCING_ENTITY
        token = None
        if workers is not None:
            token = store_transport_admission.set(workers.sourcing_transport if sourcing else workers.transport)
        try:
            context = copy_context()
        finally:
            if token is not None:
                store_transport_admission.reset(token)
        if sourcing:
            pool = _SOURCING_EXECUTOR if workers is None else workers.sourcing
        elif workers is None:
            pool = _STATEFUL_EXECUTOR if tool_name in STORE_STATEFUL_TOOLS else _READ_EXECUTOR
        else:
            pool = workers.stateful if tool_name in STORE_STATEFUL_TOOLS else workers.reads
        try:
            return await pool.run(partial(context.run, function, *args, **kwargs))
        except ListingExecutionError as error:
            return _execution_failure(tool_name, error)

    return wrapped
