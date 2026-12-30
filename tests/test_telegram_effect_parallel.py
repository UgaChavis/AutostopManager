from __future__ import annotations

import asyncio
import gc
import weakref
from contextlib import suppress
from functools import partial

import pytest

from autostop_manager.telegram_effects import EffectExecutor, EffectQueueError


def test_five_client_effects_overlap_and_each_job_stays_serial():
    async def scenario():
        executor = EffectExecutor()
        entered = set()
        ready, release = asyncio.Event(), asyncio.Event()
        second_started = asyncio.Event()

        async def work(number):
            entered.add(number)
            if len(entered) == 5:
                ready.set()
            await release.wait()
            return number

        async def second():
            second_started.set()
            return "second"

        clients = [
            asyncio.create_task(executor.submit(partial(work, n), timeout=2, job_id=f"job-{n}")) for n in range(5)
        ]
        try:
            await asyncio.wait_for(ready.wait(), 1)
            next_request = asyncio.create_task(executor.submit(second, timeout=2, job_id="job-0"))
            await asyncio.sleep(0)
            assert executor.queued == 1 and not second_started.is_set()
            assert all(executor.has_job_work(f"job-{n}") for n in range(5))
            release.set()
            assert await asyncio.gather(*clients) == list(range(5))
            assert await next_request == "second"
        finally:
            release.set()
            await executor.close()

    asyncio.run(scenario())


def test_stuck_client_does_not_hold_other_client_or_service_lane():
    async def scenario():
        executor = EffectExecutor(cleanup_seconds=0.01)
        release = asyncio.Event()

        async def stuck():
            with suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
            await release.wait()

        async def healthy():
            return "verified"

        try:
            with pytest.raises(EffectQueueError, match="bridge_effect_timeout"):
                await executor.submit(stuck, timeout=0.01, job_id="stuck")
            assert executor.has_job_work("stuck")
            assert await executor.submit(healthy, timeout=1, job_id="healthy") == "verified"
            assert await executor.submit(healthy, timeout=1) == "verified"
            with pytest.raises(EffectQueueError, match="bridge_effects_held"):
                await executor.submit(healthy, timeout=1, job_id="stuck")
        finally:
            release.set()
            await executor.close()

    asyncio.run(scenario())


def test_default_queue_has_no_eight_request_limit_and_cancelled_waiters_never_run():
    async def scenario():
        executor = EffectExecutor()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def first():
            entered.set()
            await release.wait()

        async def waiting(number):
            calls.append(number)

        first_request = asyncio.create_task(executor.submit(first, timeout=2, job_id="same"))
        await entered.wait()
        pending = [
            asyncio.create_task(executor.submit(partial(waiting, n), timeout=2, job_id="same")) for n in range(12)
        ]
        try:
            await asyncio.sleep(0)
            assert executor.queued == 12
            pending[0].cancel()
            with suppress(asyncio.CancelledError):
                await pending[0]
            release.set()
            await asyncio.gather(first_request, *pending[1:])
            assert calls == list(range(1, 12))
        finally:
            release.set()
            await executor.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("job_id", [None, "private"])
@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("scheduled", [False, True])
def test_cancelled_before_first_invocation_does_not_start_an_effect(job_id, shutdown, scheduled):
    async def scenario():
        executor = EffectExecutor()
        calls = []

        async def operation():
            calls.append("started")

        try:
            caller = asyncio.create_task(executor.submit(operation, timeout=5, job_id=job_id))
            await asyncio.sleep(0)
            if scheduled:
                # The worker created the operation task, but the factory has not run.
                await asyncio.sleep(0)
            assert executor.active and not calls
            if shutdown:
                await executor.close()
                with pytest.raises(EffectQueueError):
                    await asyncio.wait_for(caller, 1)
            else:
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
                await executor.submit(lambda: asyncio.sleep(0), timeout=5, job_id=job_id)
            assert not calls
        finally:
            await executor.close()

    asyncio.run(scenario())


def test_shutdown_rejects_queued_effect_without_stranding_either_waiter():
    async def scenario():
        executor = EffectExecutor()
        started = asyncio.Event()
        release = asyncio.Event()

        async def active():
            started.set()
            await release.wait()

        async def queued():
            pytest.fail("queued effect was started during shutdown")

        first = asyncio.create_task(executor.submit(active, timeout=5))
        try:
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(executor.submit(queued, timeout=5))
            await asyncio.sleep(0)
            assert executor.queued == 1
            await executor.close()
            with pytest.raises(EffectQueueError, match="bridge_effect_cancelled"):
                await asyncio.wait_for(first, 1)
            with pytest.raises(EffectQueueError, match="bridge_effects_held"):
                await asyncio.wait_for(second, 1)
            assert not executor.active and executor.queued == 0
        finally:
            release.set()
            await executor.close()

    asyncio.run(scenario())


def test_deadline_is_checked_on_invocation_after_a_loop_stall(monkeypatch):
    async def scenario():
        executor = EffectExecutor()
        loop = asyncio.get_running_loop()
        clock = loop.time
        calls = []

        async def operation():
            calls.append("started")

        def stall():
            monkeypatch.setattr(loop, "time", lambda: clock() + 30)

        try:
            caller = asyncio.create_task(executor.submit(operation, timeout=5))
            await asyncio.sleep(0)
            # The consumer schedules the operation, then an unrelated callback delays it.
            loop.call_soon(stall)
            with pytest.raises(EffectQueueError, match="bridge_effect_timeout"):
                await caller
            assert not calls
        finally:
            await executor.close()

    asyncio.run(scenario())


def test_cancelled_queue_entries_release_their_request_before_the_deadline():
    async def scenario():
        executor = EffectExecutor()
        entered, release = asyncio.Event(), asyncio.Event()

        async def busy():
            entered.set()
            await release.wait()

        async def cancel_waiter():
            async def waiting():
                pytest.fail("a cancelled request was issued")

            waiter = asyncio.create_task(executor.submit(waiting, timeout=60))
            await asyncio.sleep(0)
            assert executor.queued == 1
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            return weakref.ref(waiting)

        first = asyncio.create_task(executor.submit(busy, timeout=10))
        try:
            await entered.wait()
            requests = [await cancel_waiter() for _ in range(3)]
            await asyncio.sleep(0)
            gc.collect()
            assert executor.queued == 0
            assert all(request() is None for request in requests)
        finally:
            release.set()
            await first
            await executor.close()

    asyncio.run(scenario())
