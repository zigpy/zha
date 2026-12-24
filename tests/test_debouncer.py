"""Tests for debouncer implementation."""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from zha.application.gateway import Gateway
from zha.debounce import Debouncer

_LOGGER = logging.getLogger(__name__)


async def test_immediate_works(zha_gateway: Gateway) -> None:
    """Test immediate works."""
    calls: list[None] = []
    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.01,
        immediate=True,
        function=AsyncMock(side_effect=lambda: calls.append(None)),
    )

    # Call when nothing happening
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is False

    # Call when cooldown active setting execute at end to True
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is True

    # Canceling debounce in cooldown
    debouncer.async_cancel()
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Call and let timer run out
    await debouncer.async_call()
    assert len(calls) == 2
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Test calling while executing doesn't execute now, but marks the call pending
    # (see test_call_while_executing_runs_after_cooldown).
    await debouncer._execute_lock.acquire()
    await debouncer.async_call()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is True
    debouncer._execute_lock.release()


async def test_immediate_works_with_callback_function(zha_gateway: Gateway) -> None:
    """Test immediate works with callback function."""
    calls: list[None] = []
    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.01,
        immediate=True,
        function=Mock(side_effect=lambda: calls.append(None)),
    )

    # Call when nothing happening
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is False

    debouncer.async_cancel()


async def test_immediate_works_with_passed_callback_function_raises(
    zha_gateway: Gateway,
) -> None:
    """Test immediate works with a callback function that raises."""
    calls: list[None] = []

    def _append_and_raise() -> None:
        calls.append(None)
        raise RuntimeError("forced_raise")

    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.01,
        immediate=True,
        function=_append_and_raise,
    )

    # Call when nothing happening
    with pytest.raises(RuntimeError, match="forced_raise"):
        await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is False

    # Call when cooldown active setting execute at end to True
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is True

    # Canceling debounce in cooldown
    debouncer.async_cancel()
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Call and let timer run out
    with pytest.raises(RuntimeError, match="forced_raise"):
        await debouncer.async_call()
    assert len(calls) == 2
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Test calling while executing doesn't execute now, but marks the call pending
    # (see test_call_while_executing_runs_after_cooldown).
    await debouncer._execute_lock.acquire()
    await debouncer.async_call()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is True
    debouncer._execute_lock.release()


async def test_immediate_works_with_passed_coroutine_raises(
    zha_gateway: Gateway,
) -> None:
    """Test immediate works with a coroutine that raises."""
    calls: list[None] = []

    async def _append_and_raise() -> None:
        calls.append(None)
        raise RuntimeError("forced_raise")

    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.01,
        immediate=True,
        function=_append_and_raise,
    )

    # Call when nothing happening
    with pytest.raises(RuntimeError, match="forced_raise"):
        await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is False

    # Call when cooldown active setting execute at end to True
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is True

    # Canceling debounce in cooldown
    debouncer.async_cancel()
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Call and let timer run out
    with pytest.raises(RuntimeError, match="forced_raise"):
        await debouncer.async_call()
    assert len(calls) == 2
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Test calling while executing doesn't execute now, but marks the call pending
    # (see test_call_while_executing_runs_after_cooldown).
    await debouncer._execute_lock.acquire()
    await debouncer.async_call()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is True
    debouncer._execute_lock.release()


async def test_not_immediate_works(zha_gateway: Gateway) -> None:
    """Test immediate works."""
    calls: list[None] = []
    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.8,
        immediate=False,
        function=AsyncMock(side_effect=lambda: calls.append(None)),
    )

    # Call when nothing happening
    await debouncer.async_call()
    assert len(calls) == 0
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is True

    # Call while still on cooldown
    await debouncer.async_call()
    assert len(calls) == 0
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is True

    # Canceling while on cooldown
    debouncer.async_cancel()
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False

    # Call and let timer run out
    await debouncer.async_call()
    assert len(calls) == 0
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert len(calls) == 1
    assert debouncer._timer_task is not None
    assert debouncer._execute_at_end_of_timer is False

    # Reset debouncer
    debouncer.async_cancel()

    # Test calling while executing doesn't execute now, but marks the call pending
    # (see test_call_while_executing_runs_after_cooldown).
    await debouncer._execute_lock.acquire()
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is True
    debouncer._execute_lock.release()


async def test_shutdown(zha_gateway: Gateway, caplog: pytest.LogCaptureFixture) -> None:
    """Test shutdown."""
    calls: list[None] = []
    future = asyncio.get_running_loop().create_future()

    async def _func() -> None:
        await future
        calls.append(None)

    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.01,
        immediate=False,
        function=_func,
    )

    # Ensure shutdown during a run doesn't create a cooldown timer
    zha_gateway.async_create_task(debouncer.async_call())
    await asyncio.sleep(0.01)
    debouncer.async_shutdown()
    future.set_result(True)
    await zha_gateway.async_block_till_done()
    assert len(calls) == 1
    assert debouncer._timer_task is None

    assert "Debouncer call ignored as shutdown has been requested." not in caplog.text
    await debouncer.async_call()
    assert "Debouncer call ignored as shutdown has been requested." in caplog.text

    assert len(calls) == 1
    assert debouncer._timer_task is None


async def test_call_while_executing_runs_after_cooldown(zha_gateway: Gateway) -> None:
    """Test that calls requested while the function runs make it run once more."""
    calls: list[None] = []
    release = asyncio.Event()

    async def function() -> None:
        calls.append(None)
        await release.wait()

    debouncer = Debouncer(
        zha_gateway,
        _LOGGER,
        cooldown=0.01,
        immediate=True,
        function=function,
    )

    first_call = asyncio.create_task(debouncer.async_call())
    await asyncio.sleep(0.001)
    assert len(calls) == 1
    assert debouncer._execute_lock.locked()

    # A call while the function runs doesn't run it now
    await debouncer.async_call()
    assert len(calls) == 1
    assert debouncer._execute_at_end_of_timer is True

    # Once the running call and its cooldown are over, it runs once more
    release.set()
    await first_call
    assert len(calls) == 1
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert len(calls) == 2
    assert debouncer._timer_task is None
    assert debouncer._execute_at_end_of_timer is False
