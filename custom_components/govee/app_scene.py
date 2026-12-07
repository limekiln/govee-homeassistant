"""Scenes started outside Home Assistant (Govee app, app schedules, voice).

Fork patch (limekiln/govee-homeassistant). A light that changes mode pushes
its own ``aa 05 <mode> ..`` report over AWS IoT, also when the change came
from the Govee app. Mode ``0x04`` is a scene, followed by its scene code
(little-endian), the ``sceneCode`` of Govee's scene library
(``docs/govee-protocol-reference.md`` 4.4 and 6.8). Upstream reads this frame
only for DreamView (``update_dreamview_from_frames``), so a scene started in
the app never reaches the scene select or the light's effect.

This module turns the report into the state the scene select and the light
entity already read: ``active_scene`` (scene id as string),
``active_scene_param_id`` and ``active_scene_name``. The code is resolved
through the library of the device's SKU, fetched once per SKU. The library's
``(sceneId, scenceParamId)`` pairs are the ``{id, paramId}`` values of the
Developer API scene catalog the select is built from. Any other mode clears
the scene, the same way a push already ends HA's optimistic state.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .api.auth import GOVEE_APP_VERSION
from .models.state import GoveeDeviceState

_LOGGER = logging.getLogger(__name__)

SCENE_LIBRARY_URL = "https://app2.govee.com/appsku/v1/light-effect-libraries"
MODE_SCENE = 0x04
# A failed or empty library fetch is retried after this many seconds.
LIBRARY_RETRY_SECONDS = 6 * 3600
# Prefix of an active_scene that could not be resolved to a catalog scene.
UNRESOLVED_PREFIX = "app:"
# A command from the Govee app is answered at once with a short acknowledgement
# push ({"result": 1, ...}) that carries no ``aa 05`` mode report; the full
# status (with the scene) only comes with the next status query, minutes later.
# So after such an acknowledgement the device is asked for its status: once,
# ACK_QUERY_DELAY seconds later (multi-part scene commands settle first), again
# after ACK_QUERY_RETRY_DELAY if that query could not go out, and not more often
# than every ACK_QUERY_COOLDOWN seconds per device.
ACK_QUERY_DELAY = 1.5
ACK_QUERY_RETRY_DELAY = 4.0
ACK_QUERY_COOLDOWN = 10.0
# A device whose answers carry no mode report (it can't report scenes) would be
# queried on every acknowledgement: after ACK_QUERY_MAX_UNANSWERED queries in a
# row without a report, stop for ACK_QUERY_BACKOFF seconds.
ACK_QUERY_MAX_UNANSWERED = 2
ACK_QUERY_BACKOFF = 600.0

SceneRef = tuple[int, int | None, str]


def mode_from_frames(frames: Iterable[bytes]) -> tuple[int, int | None] | None:
    """Return ``(mode, scene code)`` from the first valid ``aa 05`` frame.

    Only a full 20-byte frame with a valid XOR checksum counts. The scene
    code is only read for mode ``0x04`` (scene); it is ``None`` otherwise.
    """
    for raw in frames:
        if len(raw) != 20 or raw[0] != 0xAA or raw[1] != 0x05:
            continue
        checksum = 0
        for byte in raw[:19]:
            checksum ^= byte
        if checksum != raw[19]:
            continue
        mode = raw[2]
        code = raw[3] | (raw[4] << 8) if mode == MODE_SCENE else None
        return mode, code
    return None


def parse_scene_library(data: Any) -> dict[int, SceneRef]:
    """Map every scene code in a light-effect-libraries answer to ``(id, paramId, name)``."""
    codes: dict[int, SceneRef] = {}
    if not isinstance(data, dict):
        return codes
    payload = data.get("data")
    categories = payload.get("categories") if isinstance(payload, dict) else None
    for category in categories or []:
        if not isinstance(category, dict):
            continue
        for scene in category.get("scenes") or []:
            if not isinstance(scene, dict):
                continue
            scene_id = scene.get("sceneId")
            if not isinstance(scene_id, int) or isinstance(scene_id, bool):
                continue
            name = scene.get("sceneName") or f"Scene {scene_id}"
            for effect in scene.get("lightEffects") or []:
                if not isinstance(effect, dict):
                    continue
                code = effect.get("sceneCode")
                param_id = effect.get("scenceParamId")
                if isinstance(code, int) and not isinstance(code, bool) and code > 0:
                    codes.setdefault(
                        code,
                        (scene_id, param_id if isinstance(param_id, int) and not isinstance(param_id, bool) else None, name),
                    )
            top_code = scene.get("sceneCode")
            if isinstance(top_code, int) and not isinstance(top_code, bool) and top_code > 0:
                codes.setdefault(top_code, (scene_id, None, name))
    return codes


def _set_scene(state: GoveeDeviceState, scene_id: str, param_id: int | None, name: str) -> None:
    state.active_scene = scene_id
    state.active_scene_param_id = param_id
    state.active_scene_name = name
    state.last_scene_id = scene_id
    state.last_scene_name = name
    state.last_scene_param_id = param_id


def _clear_scene(state: GoveeDeviceState) -> None:
    state.active_scene = None
    state.active_scene_name = None
    state.active_scene_param_id = None


class AppSceneTracker:
    """Follow the light's own mode report into the scene state."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        get_state: Callable[[str], GoveeDeviceState | None],
        on_change: Callable[[], None],
        schedule: Callable[[Any, str], Any],
        fetch: Callable[[str], Any] | None = None,
        request_status: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        """Initialize.

        Args:
            hass: Home Assistant, for the shared HTTP session.
            get_state: Returns the coordinator's state for a device id.
            on_change: Called after a late library lookup changed a state.
            schedule: Runs a coroutine in the background (coroutine, name).
            fetch: Coroutine function returning the library JSON of a SKU
                (tests inject one; default is the Govee app endpoint).
            request_status: Coroutine function that asks a device for a status
                push and returns whether the query went out (the coordinator's
                ``async_request_status``); None disables the follow-up query.
        """
        self._hass = hass
        self._get_state = get_state
        self._on_change = on_change
        self._schedule = schedule
        self._fetch = fetch or self._fetch_library
        self._libraries: dict[str, dict[int, SceneRef]] = {}
        self._failed_at: dict[str, float] = {}
        self._loading: set[str] = set()
        # Devices waiting for their SKU's library: device_id -> (sku, code)
        self._waiting: dict[str, tuple[str, int]] = {}
        self._request_status = request_status
        self._last_ack_query: dict[str, float] = {}
        self._ack_unanswered: dict[str, int] = {}
        self._ack_blocked_until: dict[str, float] = {}

    @callback
    def apply(
        self,
        device_id: str,
        sku: str,
        state: GoveeDeviceState,
        frames: Iterable[bytes],
        *,
        ack: bool = False,
    ) -> None:
        """Apply a push's mode report to ``state`` (no report: no change).

        ``ack``: the push is a command acknowledgement (it has a ``result``
        key). Without a mode report it triggers a status query, so a scene
        started in the app shows within seconds instead of minutes.
        """
        report = mode_from_frames(frames)
        if report is None:
            if ack:
                self._query_after_ack(device_id)
            return
        self._ack_unanswered.pop(device_id, None)
        mode, code = report
        sku = sku.upper()
        if mode != MODE_SCENE or code is None:
            self._waiting.pop(device_id, None)
            if state.active_scene is not None:
                _clear_scene(state)
            return

        library = self._libraries.get(sku)
        if library is None:
            self._waiting[device_id] = (sku, code)
            self._mark_unresolved(state, code)
            self._load_library(sku)
            return
        self._waiting.pop(device_id, None)
        self._apply_code(state, library, code)

    def _query_after_ack(self, device_id: str) -> None:
        if self._request_status is None:
            return
        now = time.monotonic()
        if now < self._ack_blocked_until.get(device_id, 0.0):
            return
        last = self._last_ack_query.get(device_id)
        if last is not None and now - last < ACK_QUERY_COOLDOWN:
            return
        unanswered = self._ack_unanswered.get(device_id, 0)
        if unanswered >= ACK_QUERY_MAX_UNANSWERED:
            # The last queries brought no mode report: this device doesn't send one.
            self._ack_blocked_until[device_id] = now + ACK_QUERY_BACKOFF
            self._ack_unanswered.pop(device_id, None)
            _LOGGER.debug("No mode report from %s after %d status queries, pausing them", device_id, unanswered)
            return
        self._ack_unanswered[device_id] = unanswered + 1
        self._last_ack_query[device_id] = now
        self._schedule(self._async_query_after_ack(device_id), f"govee_app_scene_status_{device_id}")

    async def _async_query_after_ack(self, device_id: str) -> None:
        assert self._request_status is not None
        for delay in (ACK_QUERY_DELAY, ACK_QUERY_RETRY_DELAY):
            await asyncio.sleep(delay)
            try:
                if await self._request_status(device_id):
                    return
            except Exception as err:  # noqa: BLE001 - a failed query only delays detection
                _LOGGER.debug("Status query after acknowledgement failed for %s: %s", device_id, err)
                return

    def _apply_code(self, state: GoveeDeviceState, library: dict[int, SceneRef], code: int) -> None:
        ref = library.get(code)
        if ref is None:
            self._mark_unresolved(state, code)
            return
        scene_id, param_id, name = ref
        if state.active_scene == str(scene_id) and state.active_scene_param_id in (param_id, None):
            # Already showing this scene (e.g. HA activated it); keep HA's name.
            if state.active_scene_param_id is None and param_id is not None:
                state.active_scene_param_id = param_id
            return
        _set_scene(state, str(scene_id), param_id, name)

    @staticmethod
    def _mark_unresolved(state: GoveeDeviceState, code: int) -> None:
        """Show a scene runs even when its code is unknown (DIY, snapshot, library not loaded yet)."""
        state.active_scene = f"{UNRESOLVED_PREFIX}{code}"
        state.active_scene_param_id = None
        state.active_scene_name = f"Scene {code}"

    def _load_library(self, sku: str) -> None:
        if sku in self._loading:
            return
        failed_at = self._failed_at.get(sku)
        if failed_at is not None and time.monotonic() - failed_at < LIBRARY_RETRY_SECONDS:
            return
        self._loading.add(sku)
        self._schedule(self._async_load_library(sku), f"govee_app_scene_library_{sku}")

    async def _async_load_library(self, sku: str) -> None:
        try:
            data = await self._fetch(sku)
            library = parse_scene_library(data)
        except Exception as err:  # noqa: BLE001 - any failure only delays detection
            _LOGGER.debug("Scene library for %s not loaded: %s", sku, err)
            library = {}
        finally:
            self._loading.discard(sku)
        if not library:
            self._failed_at[sku] = time.monotonic()
            return
        self._failed_at.pop(sku, None)
        self._libraries[sku] = library
        _LOGGER.debug("Scene library for %s: %d scene codes", sku, len(library))
        changed = False
        for device_id, (waiting_sku, code) in list(self._waiting.items()):
            if waiting_sku != sku:
                continue
            self._waiting.pop(device_id, None)
            state = self._get_state(device_id)
            if state is None or not (state.active_scene or "").startswith(UNRESOLVED_PREFIX):
                continue
            before = (state.active_scene, state.active_scene_param_id, state.active_scene_name)
            self._apply_code(state, library, code)
            changed = changed or before != (state.active_scene, state.active_scene_param_id, state.active_scene_name)
        if changed:
            self._on_change()

    async def _fetch_library(self, sku: str) -> Any:
        """Fetch the public scene library of a SKU (no account needed)."""
        from homeassistant.helpers.aiohttp_client import async_get_clientsession  # noqa: PLC0415

        session = async_get_clientsession(self._hass)
        async with session.get(
            SCENE_LIBRARY_URL,
            params={"sku": sku},
            headers={"AppVersion": GOVEE_APP_VERSION},
            timeout=30,
        ) as response:
            response.raise_for_status()
            return await response.json(content_type=None)
