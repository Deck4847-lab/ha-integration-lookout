"""Lookout's state: pairing requests, paired screens and their open connections."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import hmac
import logging
import secrets
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    AUTH_WINDOW,
    CONF_CAMERAS,
    CONF_KEY_HASH,
    CONF_SCREEN_ID,
    CONF_SECONDS,
    DEFAULT_SECONDS,
    FULL_SCREEN_MAX,
    JOIN_TTL,
    JOIN_WINDOW,
    JOINS_PER_IP,
    LIGHT_OFF_AFTER,
    MAX_AUTH_FAILURES,
    MAX_PENDING_JOINS,
    SIGNAL_CONNECTED,
    VIEW_MARGIN,
)
from .live import LiveFeeds

_LOGGER = logging.getLogger(__name__)

# No 0/O, 1/I/L: the code is read off a TV across the room.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def hash_secret(secret: str) -> str:
    """Keys are stored only as hashes."""
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass
class JoinRequest:
    """A screen asking to be paired; waits for someone to confirm it in Home Assistant."""

    request_id: str
    screen_id: str
    name: str
    model: str
    code: str
    secret_hash: str
    remote: str
    created: float = field(default_factory=time.monotonic)
    status: str = "pending"  # pending → approved (key waiting to be collected)
    key: str | None = None
    flow_id: str | None = None

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > JOIN_TTL


@dataclass
class Screen:
    """A paired screen."""

    screen_id: str
    entry_id: str
    name: str
    key_hash: str
    cameras: list[str]  # on request (remote button, tile), in order; Left/Right flips
    seconds: int
    queues: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    # Cameras sent to this screen in a popup, and until when it may fetch them.
    sent: dict[str, float] = field(default_factory=dict)
    streams: int = 0  # camera streams the screen has open right now
    lit: set[str] = field(default_factory=set)  # lights this screen turned on
    lights_off: asyncio.TimerHandle | None = None

    @property
    def connected(self) -> bool:
        return bool(self.queues)

    def may_view(self, camera: str) -> bool:
        """Only the screen's own on-request cameras, or one it was sent recently."""
        if camera in self.cameras:
            return True
        until = self.sent.get(camera)
        return until is not None and until > time.monotonic()


class LookoutHub:
    """Everything Lookout keeps in memory while Home Assistant runs."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.joins: dict[str, JoinRequest] = {}
        self.screens: dict[str, Screen] = {}
        self._join_times: dict[str, list[float]] = {}
        self._failures: dict[str, list[float]] = {}
        self._warned: dict[str, float] = {}
        self._popup_seq = 0
        # Popups that can be snoozed: popup number → (screen, timer, minutes, until when).
        self._snoozes: dict[int, tuple[str, str, int | None, float]] = {}
        self.live = LiveFeeds(hass)

    # ------------------------------------------------------------------ rate limits

    @staticmethod
    def _recent(times: list[float], window: float) -> list[float]:
        now = time.monotonic()
        return [t for t in times if now - t < window]

    def join_allowed(self, remote: str) -> bool:
        times = self._recent(self._join_times.get(remote, []), JOIN_WINDOW)
        if len(times) >= JOINS_PER_IP:
            self._join_times[remote] = times
            return False
        times.append(time.monotonic())
        self._join_times[remote] = times
        return True

    def blocked(self, remote: str) -> bool:
        times = self._recent(self._failures.get(remote, []), AUTH_WINDOW)
        self._failures[remote] = times
        return len(times) >= MAX_AUTH_FAILURES

    def auth_failed(self, remote: str, what: str) -> None:
        self._failures.setdefault(remote, []).append(time.monotonic())
        # One warning per address per window, so a forgotten screen doesn't flood the log.
        now = time.monotonic()
        if now - self._warned.get(remote, -AUTH_WINDOW) >= AUTH_WINDOW:
            self._warned[remote] = now
            _LOGGER.warning(
                "Refused %s from %s (wrong or unknown key). A screen that was removed "
                "from Lookout needs pairing again",
                what,
                remote,
            )

    # ------------------------------------------------------------------ pairing

    @callback
    def add_join(
        self, screen_id: str, name: str, model: str, remote: str
    ) -> tuple[JoinRequest, str]:
        """Record a pairing request; returns it with the secret the screen polls with."""
        self.prune_joins()
        # A screen asking again replaces its earlier request (and its discovery card).
        for old in [j for j in self.joins.values() if j.screen_id == screen_id]:
            self.drop_join(old)
        pending = sorted(self.joins.values(), key=lambda j: j.created)
        while len(pending) >= MAX_PENDING_JOINS:
            self.drop_join(pending.pop(0))
        secret = secrets.token_urlsafe(32)
        raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        req = JoinRequest(
            request_id=secrets.token_urlsafe(16),
            screen_id=screen_id,
            name=name,
            model=model,
            code=f"{raw[:3]}-{raw[3:]}",
            secret_hash=hash_secret(secret),
            remote=remote,
        )
        self.joins[req.request_id] = req
        return req, secret

    @callback
    def drop_join(self, req: JoinRequest) -> None:
        self.joins.pop(req.request_id, None)
        if req.flow_id and req.status == "pending":
            try:
                self.hass.config_entries.flow.async_abort(req.flow_id)
            except UnknownFlow:
                pass

    @callback
    def prune_joins(self) -> None:
        for req in [j for j in self.joins.values() if j.expired]:
            self.drop_join(req)

    def find_join(self, request_id: str, secret: str) -> JoinRequest | None:
        req = self.joins.get(request_id)
        if req is None or not hmac.compare_digest(req.secret_hash, hash_secret(secret)):
            return None
        if req.expired:
            self.drop_join(req)
            return None
        return req

    @callback
    def approve(self, req: JoinRequest) -> str:
        """Confirmed in Home Assistant: make the screen's key, held until it collects it."""
        key = secrets.token_urlsafe(32)
        req.status = "approved"
        req.key = key
        req.created = time.monotonic()  # the screen has JOIN_TTL to collect it
        return key

    # ------------------------------------------------------------------ screens

    @callback
    def register(self, entry: ConfigEntry) -> Screen:
        screen = Screen(
            screen_id=entry.data[CONF_SCREEN_ID],
            entry_id=entry.entry_id,
            name=entry.title,
            key_hash=entry.data[CONF_KEY_HASH],
            cameras=list(entry.options.get(CONF_CAMERAS) or []),
            seconds=int(entry.options.get(CONF_SECONDS, DEFAULT_SECONDS)),
        )
        self.screens[screen.screen_id] = screen
        return screen

    @callback
    def unregister(self, screen_id: str) -> None:
        screen = self.screens.pop(screen_id, None)
        if screen is not None:
            self._end_streams(screen)
            if screen.lit:
                self.hass.async_create_task(self._lights_off(screen, force=True))

    @callback
    def close_all(self, *_: Any) -> None:
        """Home Assistant is stopping: end every open connection."""
        for screen in self.screens.values():
            self._end_streams(screen)
        self.hass.async_create_task(self.live.stop_all())

    @staticmethod
    def _end_streams(screen: Screen) -> None:
        for queue in list(screen.queues):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def authenticate(self, key: str) -> Screen | None:
        wanted = hash_secret(key)
        for screen in self.screens.values():
            if hmac.compare_digest(screen.key_hash, wanted):
                return screen
        return None

    @callback
    def connect(self, screen: Screen) -> asyncio.Queue[dict[str, Any] | None]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=20)
        screen.queues.add(queue)
        if len(screen.queues) == 1:
            async_dispatcher_send(self.hass, SIGNAL_CONNECTED.format(screen.screen_id))
        return queue

    @callback
    def disconnect(self, screen: Screen, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        screen.queues.discard(queue)
        if not screen.queues:
            async_dispatcher_send(self.hass, SIGNAL_CONNECTED.format(screen.screen_id))

    @staticmethod
    def _push(screen: Screen, event: dict[str, Any]) -> None:
        for queue in list(screen.queues):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                _LOGGER.debug("Screen %s isn't reading its events; dropped one", screen.name)

    @callback
    def show(
        self,
        screen: Screen,
        camera: str,
        title: str,
        seconds: int | None,
        pause: bool,
        snooze_timer: str | None = None,
        snooze_minutes: int | None = None,
    ) -> None:
        seconds = seconds or screen.seconds
        until = time.monotonic() + seconds + FULL_SCREEN_MAX + VIEW_MARGIN
        screen.sent[camera] = until
        if screen.connected:
            self.live.warm(camera)
        self._popup_seq += 1
        event: dict[str, Any] = {
            "type": "popup",
            "popup": self._popup_seq,
            "camera": camera,
            "title": title,
            "seconds": seconds,
            "pause": pause,
            "light": self.light_for(camera) is not None,
        }
        if snooze_timer:
            now = time.monotonic()
            self._snoozes = {k: v for k, v in self._snoozes.items() if v[3] > now}
            self._snoozes[self._popup_seq] = (screen.screen_id, snooze_timer, snooze_minutes, until)
            event["snooze"] = duration_text(snooze_minutes)
        self._push(screen, event)

    @callback
    def close(self, screen: Screen) -> None:
        self._push(screen, {"type": "close"})

    # ------------------------------------------------------------------ snooze

    async def snooze(self, screen: Screen, popup: int) -> str | None:
        """Back held on a popup sent with a snooze timer: start it. None if it can't be."""
        found = self._snoozes.get(popup)
        if found is None or found[0] != screen.screen_id or found[3] < time.monotonic():
            return None
        _, timer, minutes, _ = found
        data: dict[str, Any] = {"entity_id": timer}
        if minutes:
            data["duration"] = minutes * 60
        await self.hass.services.async_call("timer", "start", data, blocking=True)
        _LOGGER.info("%s snoozed popups with %s", screen.name, timer)
        return duration_text(minutes)

    # ------------------------------------------------------------------ camera names

    def camera_name(self, camera: str) -> str:
        """The camera's own name for captions: "Doorbell", not its stream's "Doorbell Fluent".
        That is the device's name when the entity is named after its device, unless someone
        gave the entity a name of its own."""
        state = self.hass.states.get(camera)
        name = state.name if state else camera
        entry = er.async_get(self.hass).async_get(camera)
        if entry is None or entry.device_id is None or entry.name:
            return name
        device = dr.async_get(self.hass).async_get(entry.device_id)
        device_name = device and (device.name_by_user or device.name)
        if device_name and name.startswith(device_name):
            return device_name
        return name

    # ------------------------------------------------------------------ camera lights

    def light_for(self, camera: str) -> str | None:
        """The camera's own visible light: a light on the camera's device (a Reolink floodlight;
        settings-type lights such as a status LED don't count)."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(camera)
        if entry is None or entry.device_id is None:
            return None
        lights = [
            e
            for e in er.async_entries_for_device(registry, entry.device_id)
            if e.domain == "light" and e.entity_category is None and e.disabled_by is None
        ]
        flood = [e for e in lights if e.translation_key == "floodlight"]
        if len(flood) == 1:
            return flood[0].entity_id
        return lights[0].entity_id if len(lights) == 1 else None

    async def toggle_light(self, screen: Screen, camera: str) -> bool | None:
        """Switches the camera's light; returns whether it's now on (None: no light)."""
        light = self.light_for(camera)
        if light is None:
            return None
        state = self.hass.states.get(light)
        turn_on = state is None or state.state != STATE_ON
        await self.hass.services.async_call(
            "light", "turn_on" if turn_on else "turn_off", {"entity_id": light}, blocking=True
        )
        if turn_on:
            screen.lit.add(light)
            if screen.streams == 0:
                self._schedule_lights_off(screen)
        else:
            screen.lit.discard(light)
        _LOGGER.debug("%s turned %s %s", screen.name, light, "on" if turn_on else "off")
        return turn_on

    @callback
    def stream_opened(self, screen: Screen) -> None:
        screen.streams += 1
        if screen.lights_off is not None:
            screen.lights_off.cancel()
            screen.lights_off = None

    @callback
    def stream_closed(self, screen: Screen) -> None:
        screen.streams = max(0, screen.streams - 1)
        if screen.streams == 0 and screen.lit:
            self._schedule_lights_off(screen)

    @callback
    def _schedule_lights_off(self, screen: Screen) -> None:
        """The screen closed its cameras: its lights go off unless it opens one again soon."""
        if screen.lights_off is not None:
            screen.lights_off.cancel()
        screen.lights_off = self.hass.loop.call_later(
            LIGHT_OFF_AFTER,
            lambda: self.hass.async_create_task(self._lights_off(screen)),
        )

    async def _lights_off(self, screen: Screen, force: bool = False) -> None:
        screen.lights_off = None
        if screen.streams and not force:
            return
        lights, screen.lit = sorted(screen.lit), set()
        for light in lights:
            state = self.hass.states.get(light)
            if state is None or state.state != STATE_ON:
                continue  # already off (by hand, or by the camera)
            try:
                await self.hass.services.async_call(
                    "light", "turn_off", {"entity_id": light}, blocking=True
                )
                _LOGGER.debug("%s closed its cameras: turned %s off", screen.name, light)
            except HomeAssistantError as err:
                _LOGGER.warning("Couldn't turn %s off: %s", light, err)


def duration_text(minutes: int | None) -> str:
    """120 → "2 h", 90 → "90 min"; none → ""."""
    if not minutes:
        return ""
    return f"{minutes // 60} h" if minutes >= 60 and minutes % 60 == 0 else f"{minutes} min"
