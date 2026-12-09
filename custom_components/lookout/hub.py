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
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow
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
    ) -> None:
        seconds = seconds or screen.seconds
        screen.sent[camera] = time.monotonic() + seconds + FULL_SCREEN_MAX + VIEW_MARGIN
        if screen.connected:
            self.live.warm(camera)
        self._popup_seq += 1
        self._push(
            screen,
            {
                "type": "popup",
                "popup": self._popup_seq,
                "camera": camera,
                "title": title,
                "seconds": seconds,
                "pause": pause,
            },
        )

    @callback
    def close(self, screen: Screen) -> None:
        self._push(screen, {"type": "close"})
