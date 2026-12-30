"""Debounce helper."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import inspect
from logging import Logger
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from zha.application.gateway import Gateway


class Debouncer:
    """Class to rate limit calls to a specific command."""

    def __init__(
        self,
        gateway: Gateway,
        logger: Logger,
        *,
        cooldown: float,
        immediate: bool,
        function: Callable[[], Any],
    ) -> None:
        """Initialize debounce.

        immediate: indicate if the function needs to be called right away and
                   wait <cooldown> until executing next invocation.
        """
        self.gateway = gateway
        self.logger = logger
        self.function = function
        self.cooldown = cooldown
        self.immediate = immediate
        self._timer_task: asyncio.TimerHandle | None = None
        self._execute_at_end_of_timer: bool = False
        self._execute_lock = asyncio.Lock()
        self._shutdown_requested = False

    async def _call_function(self) -> None:
        """Call the function, a coroutine function in a task of the gateway."""
        if inspect.iscoroutinefunction(self.function):
            await self.gateway.async_create_task(
                self.function(), f"debouncer {self.function}", eager_start=True
            )
        else:
            self.function()

    def _async_schedule_or_call_now(self) -> bool:
        """Check if a call should be scheduled.

        Returns True if the function should be called immediately.

        Returns False if there is nothing to do.
        """
        if self._shutdown_requested:
            self.logger.debug("Debouncer call ignored as shutdown has been requested.")
            return False

        if self._timer_task:
            self._execute_at_end_of_timer = True
            return False

        # Locked means a call is in progress. It may have read its inputs before this
        # request, so run again once its cooldown ends (scheduled when it finishes).
        if self._execute_lock.locked():
            self._execute_at_end_of_timer = True
            return False

        if not self.immediate:
            self._execute_at_end_of_timer = True
            self._schedule_timer()
            return False

        return True

    async def async_call(self) -> None:
        """Call the function."""
        if not self._async_schedule_or_call_now():
            return

        async with self._execute_lock:
            # Abort if timer got set while we're waiting for the lock.
            if self._timer_task:
                return

            try:
                await self._call_function()
            finally:
                self._schedule_timer()

    async def _handle_timer_finish(self) -> None:
        """Handle a finished timer."""
        self._execute_at_end_of_timer = False

        # Locked means a call is in progress. Any call is good, so abort.
        if self._execute_lock.locked():
            return

        async with self._execute_lock:
            # Abort if timer got set while we're waiting for the lock.
            if self._timer_task:
                return

            try:
                await self._call_function()
            except Exception:  # pylint: disable=broad-except
                self.logger.exception("Unexpected exception from %s", self.function)
            finally:
                # Schedule a new timer to prevent new runs during cooldown
                self._schedule_timer()

    def async_shutdown(self) -> None:
        """Cancel any scheduled call, and prevent new runs."""
        self._shutdown_requested = True
        self.async_cancel()

    def async_cancel(self) -> None:
        """Cancel any scheduled call."""
        if self._timer_task:
            self._timer_task.cancel()
            self._timer_task = None

        self._execute_at_end_of_timer = False

    def _on_debounce(self) -> None:
        """Create job task, but only if pending."""
        self._timer_task = None
        if not self._execute_at_end_of_timer:
            return
        self._execute_at_end_of_timer = False
        self.gateway.async_create_task(
            self._handle_timer_finish(),
            f"debouncer {self.function} finish",
            eager_start=True,
        )

    def _schedule_timer(self) -> None:
        """Schedule a timer."""
        if not self._shutdown_requested:
            self._timer_task = self.gateway.loop.call_later(
                self.cooldown, self._on_debounce
            )
