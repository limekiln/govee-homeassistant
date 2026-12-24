"""Ask a light for its status after it acknowledged a command.

Fork patch (limekiln/govee-homeassistant). A scene started in the Govee app is
answered at once with a push that says only ``{"result": 1}``; the mode report
naming the scene (``aa 05``, #337) comes with the next status reply, which can
be ``mqtt_status_interval`` away. Until then an automation such as circadian
lighting may overwrite the scene. So an acknowledgement is followed by one
status query over AWS IoT, which costs no cloud API budget.

Opening the lamp's page in the app is acknowledged the same way, seconds before
the scene. The query therefore always follows the *last* acknowledgement: one
that arrives while a query is waiting or running leads to another query.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any

from homeassistant.core import callback

_LOGGER = logging.getLogger(__name__)

# Time for a scene command of several parts to settle before the query.
QUERY_DELAY = 1.5
# Least time between two queries to one device; longer than the coordinator's
# own REQUEST_STATUS_MIN_INTERVAL, which would refuse the query.
QUERY_MIN_GAP = 4.0


def is_acknowledgement(state_data: dict[str, Any]) -> bool:
    """Whether a push only acknowledges a command (a status reply carries ``onOff``)."""
    return "result" in state_data and "onOff" not in state_data


class SceneStatusQuery:
    """One status query after the last acknowledgement of each device."""

    def __init__(
        self,
        request_status: Callable[[str], Awaitable[bool]],
        schedule: Callable[[Any, str], Any],
    ) -> None:
        """Initialize.

        Args:
            request_status: Asks a device for its status; returns whether the query went out.
            schedule: Runs a coroutine in the background (coroutine, name).
        """
        self._request_status = request_status
        self._schedule = schedule
        self._last_ack: dict[str, float] = {}
        self._last_query: dict[str, float] = {}
        self._running: set[str] = set()

    @callback
    def acknowledged(self, device_id: str) -> None:
        """Note an acknowledgement and make sure a query follows it."""
        self._last_ack[device_id] = time.monotonic()
        if device_id in self._running:
            return
        self._running.add(device_id)
        self._schedule(self._run(device_id), f"govee_scene_status_{device_id}")

    async def _run(self, device_id: str) -> None:
        try:
            while True:
                ack = self._last_ack[device_id]
                if not await self._query(device_id, ack + QUERY_DELAY):
                    # Another query was in flight or just sent: once more.
                    await self._query(device_id, 0.0)
                if self._last_ack[device_id] == ack:
                    return
        except Exception as err:  # noqa: BLE001 - a failed query only delays the scene
            _LOGGER.debug("Status query after an acknowledgement failed for %s: %s", device_id, err)
        finally:
            self._running.discard(device_id)

    async def _query(self, device_id: str, not_before: float) -> bool:
        """Query once, not before the given time and QUERY_MIN_GAP after the last one."""
        due = max(not_before, self._last_query.get(device_id, float("-inf")) + QUERY_MIN_GAP)
        await asyncio.sleep(max(0.0, due - time.monotonic()))
        self._last_query[device_id] = time.monotonic()
        return await self._request_status(device_id)
