"""Tests for the gateway module."""

import asyncio
import time
from unittest.mock import MagicMock, patch

import pytest

from zha import async_ as zha_async
from zha.application.gateway import Gateway
from zha.async_ import AsyncUtilMixin


async def test_async_create_task_schedule_coroutine() -> None:
    """Test that we schedule coroutines and add jobs to the job pool."""
    loop = asyncio.get_running_loop()
    zha_gateway = MagicMock(loop=loop)

    async def job():
        pass

    with (
        patch.object(loop, "create_task", wraps=loop.create_task) as mock_create_task,
    ):
        AsyncUtilMixin.async_create_task(zha_gateway, job())

    assert len(mock_create_task.mock_calls) == 1
    assert len(zha_gateway.add_job.mock_calls) == 0


async def test_async_create_task_eager_start_schedule_coroutine() -> None:
    """Test that we schedule coroutines and add jobs to the job pool."""
    loop = asyncio.get_running_loop()
    zha_gateway = MagicMock(loop=loop)

    async def job():
        pass

    with patch.object(loop, "create_task") as mock_loop_create_task:
        task = AsyncUtilMixin.async_create_task(zha_gateway, job(), eager_start=True)
        # Should create the task directly since 3.12 supports eager_start
        assert mock_loop_create_task.call_count == 0
        assert len(zha_gateway.add_job.mock_calls) == 0
        await task


async def test_async_create_task_schedule_coroutine_with_name() -> None:
    """Test that we schedule coroutines and add jobs to the job pool with a name."""
    loop = asyncio.get_running_loop()
    zha_gateway = MagicMock(loop=loop)

    async def job():
        pass

    with (
        patch.object(loop, "create_task", wraps=loop.create_task) as mock_create_task,
    ):
        task = AsyncUtilMixin.async_create_task(zha_gateway, job(), "named task")

    assert len(mock_create_task.mock_calls) == 1
    assert len(zha_gateway.add_job.mock_calls) == 0
    assert "named task" in str(task)


async def test_async_create_task_pending_tasks_coro(zha_gateway: Gateway) -> None:
    """Add a coro to pending tasks."""
    call_count = []

    async def test_coro():
        """Test Coro."""
        call_count.append("call")

    for _ in range(2):
        zha_gateway.async_create_task(test_coro())

    assert len(zha_gateway._tracked_completable_tasks) == 2
    await zha_gateway.async_block_till_done()
    assert len(call_count) == 2
    assert len(zha_gateway._tracked_completable_tasks) == 0


@pytest.mark.parametrize("eager_start", [True, False])
async def test_background_task(zha_gateway: Gateway, eager_start: bool) -> None:
    """Test background tasks being quit."""
    result = asyncio.get_running_loop().create_future()

    async def test_task():
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            result.set_result("Foo")
            raise

    task = zha_gateway.async_create_background_task(
        test_task(), "happy task", eager_start=eager_start
    )
    assert "happy task" in str(task)
    await asyncio.sleep(0)
    await zha_gateway.shutdown()
    assert result.result() == "Foo"


async def test_async_add_executor_job_background(zha_gateway: Gateway) -> None:
    """Test running an executor job in the background."""
    calls = []

    def job():
        time.sleep(0.01)
        calls.append(1)

    async def _async_add_executor_job():
        await zha_gateway.async_add_executor_job(job)

    task = zha_gateway.async_create_background_task(
        _async_add_executor_job(), "background", eager_start=True
    )
    await zha_gateway.async_block_till_done()
    assert len(calls) == 0
    await zha_gateway.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 1
    await task


async def test_async_add_executor_job(zha_gateway: Gateway) -> None:
    """Test running an executor job."""
    calls = []

    def job():
        time.sleep(0.01)
        calls.append(1)

    async def _async_add_executor_job():
        await zha_gateway.async_add_executor_job(job)

    task = zha_gateway.async_create_task(
        _async_add_executor_job(), "background", eager_start=True
    )
    await zha_gateway.async_block_till_done()
    assert len(calls) == 1
    await task


async def test_gather_with_limited_concurrency() -> None:
    """Test gather_with_limited_concurrency limits the number of running tasks."""

    runs = 0
    now_time = time.time()

    async def _increment_runs_if_in_time():
        if time.time() - now_time > 0.1:
            return -1

        nonlocal runs
        runs += 1
        await asyncio.sleep(0.1)
        return runs

    results = await zha_async.gather_with_limited_concurrency(
        2, *(_increment_runs_if_in_time() for i in range(4))
    )

    assert results == [2, 2, -1, -1]


async def test_create_eager_task_312(zha_gateway: Gateway) -> None:  # pylint: disable=unused-argument
    """Test create_eager_task schedules a task eagerly in the event loop.

    For Python 3.12+, the task is scheduled eagerly in the event loop.
    """
    events = []

    async def _normal_task():
        events.append("normal")

    async def _eager_task():
        events.append("eager")

    task1 = zha_async.create_eager_task(_eager_task())
    task2 = asyncio.create_task(_normal_task())

    assert events == ["eager"]

    await asyncio.sleep(0)
    assert events == ["eager", "normal"]
    await task1
    await task2
