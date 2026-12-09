"""Lookout's web endpoints, used by screens.

None of these take a Home Assistant login: a screen proves itself with its own Lookout key, which
only lets it receive popups and fetch the cameras it was sent (or its own on-request cameras),
switch those cameras' own lights, and start the snooze timer a popup was sent with. The pairing
endpoints take nothing, but only create a card in Home Assistant that a person confirms.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
import json
import logging
import re
import time
from typing import Any

from aiohttp import web

from homeassistant.components import camera
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    DOMAIN,
    FRAME_INTERVAL,
    HEADER_JOIN,
    HEADER_KEY,
    HEARTBEAT,
    JOIN_TTL,
    LIVE_IDLE,
    LIVE_LINGER,
    STREAM_MAX,
    URL_CAMERA,
    URL_CAMERA_STREAM,
    URL_EVENTS,
    URL_JOIN,
    URL_JOIN_STATUS,
    URL_LIGHT,
    URL_SNOOZE,
)
from .hub import LookoutHub, Screen
from .live import LiveFeed

_LOGGER = logging.getLogger(__name__)

SCREEN_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
CAMERA_ID = re.compile(r"^camera\.[a-z0-9_]+$")
MAX_BODY = 4096


def _hub(hass: HomeAssistant) -> LookoutHub:
    return hass.data[DOMAIN]


def _remote(request: web.Request) -> str:
    # Home Assistant's own middleware has already applied use_x_forwarded_for, if configured.
    return request.remote or "unknown"


def _clean(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    text = "".join(ch if ch.isprintable() else " " for ch in text).strip()
    return text[:limit]


class _ScreenView(HomeAssistantView):
    """Base for endpoints a paired screen calls with its key."""

    requires_auth = False

    def _authorize(self, request: web.Request, what: str) -> Screen | web.Response:
        hub = _hub(request.app[KEY_HASS])
        remote = _remote(request)
        if hub.blocked(remote):
            return self.json_message("Too many wrong keys; try again later", HTTPStatus.TOO_MANY_REQUESTS)
        key = request.headers.get(HEADER_KEY, "")
        screen = hub.authenticate(key) if key else None
        if screen is None:
            if not request.app[KEY_HASS].is_running:
                # Screens reconnect as Home Assistant restarts, maybe before their entry has loaded.
                return web.json_response(
                    {"message": "Home Assistant is starting"},
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                    headers={"Retry-After": "10"},
                )
            hub.auth_failed(remote, what)
            return self.json_message("Unknown screen; pair it again", HTTPStatus.UNAUTHORIZED)
        return screen


class JoinView(HomeAssistantView):
    """A screen asks to pair. Creates a discovered-device card in Home Assistant."""

    url = URL_JOIN
    name = "api:lookout:join"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        hub = _hub(hass)
        remote = _remote(request)
        if not hub.join_allowed(remote):
            return self.json_message("Too many pairing requests; try again later", HTTPStatus.TOO_MANY_REQUESTS)
        if request.content_length is None or request.content_length > MAX_BODY:
            return self.json_message("Body missing or too large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        try:
            body = await request.json()
        except ValueError:
            return self.json_message("Body must be JSON", HTTPStatus.BAD_REQUEST)
        if not isinstance(body, dict):
            return self.json_message("Body must be a JSON object", HTTPStatus.BAD_REQUEST)
        screen_id = body.get("screen_id")
        if not isinstance(screen_id, str) or not SCREEN_ID.match(screen_id):
            return self.json_message("screen_id: 8-64 letters, digits, - or _", HTTPStatus.BAD_REQUEST)
        name = _clean(body.get("name"), 40) or "Screen"
        model = _clean(body.get("model"), 60) or "Unknown"

        req, secret = hub.add_join(screen_id, name, model, remote)
        _LOGGER.info("Pairing request from %s (%s) at %s, code %s", name, model, remote, req.code)
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_INTEGRATION_DISCOVERY},
                data={"request_id": req.request_id},
            ),
            eager_start=True,
        )
        return self.json(
            {"request": req.request_id, "secret": secret, "code": req.code, "expires": JOIN_TTL}
        )


class JoinStatusView(HomeAssistantView):
    """The pairing screen polls this; once confirmed it collects its key (once)."""

    url = URL_JOIN_STATUS
    name = "api:lookout:join_status"
    requires_auth = False

    async def get(self, request: web.Request, request_id: str) -> web.Response:
        hub = _hub(request.app[KEY_HASS])
        remote = _remote(request)
        if hub.blocked(remote):
            return self.json_message("Too many wrong requests; try again later", HTTPStatus.TOO_MANY_REQUESTS)
        req = hub.find_join(request_id, request.headers.get(HEADER_JOIN, ""))
        if req is None:
            hub.auth_failed(remote, "a pairing check")
            return self.json({"status": "unknown"}, HTTPStatus.NOT_FOUND)
        if req.status == "approved" and req.key:
            key = req.key
            hub.joins.pop(req.request_id, None)
            return self.json({"status": "approved", "key": key})
        return self.json({"status": req.status})


class EventsView(_ScreenView):
    """One long-lived connection per screen; popups are pushed down it (server-sent events)."""

    url = URL_EVENTS
    name = "api:lookout:events"

    async def get(self, request: web.Request) -> web.StreamResponse:
        screen = self._authorize(request, "an event connection")
        if isinstance(screen, web.Response):
            return screen
        hub = _hub(request.app[KEY_HASS])
        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # tells nginx-style proxies not to hold events back
            }
        )
        await response.prepare(request)
        queue = hub.connect(screen)
        try:
            hass = request.app[KEY_HASS]
            cameras = []
            for entity_id in screen.cameras:
                state = hass.states.get(entity_id)
                cameras.append(
                    {
                        "id": entity_id,
                        "name": state.name if state else entity_id,
                        "light": hub.light_for(entity_id) is not None,
                    }
                )
            await _send(
                response,
                {"type": "hello", "name": screen.name, "cameras": cameras, "seconds": screen.seconds},
            )
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), HEARTBEAT)
                except TimeoutError:
                    await response.write(b": ping\n\n")
                    continue
                if event is None:  # screen removed or reloaded, or Home Assistant stopping
                    await _send(response, {"type": "bye"})
                    break
                await _send(response, event)
        except ConnectionResetError:
            pass
        finally:
            hub.disconnect(screen, queue)
        return response


async def _send(response: web.StreamResponse, event: dict[str, Any]) -> None:
    await response.write(f"data: {json.dumps(event, separators=(',', ':'))}\n\n".encode())


class CameraView(_ScreenView):
    """One picture from a camera the screen may view."""

    url = URL_CAMERA
    name = "api:lookout:camera"

    async def get(self, request: web.Request, entity_id: str) -> web.Response:
        screen = self._authorize(request, "a camera picture")
        if isinstance(screen, web.Response):
            return screen
        if not CAMERA_ID.match(entity_id) or not screen.may_view(entity_id):
            return self.json_message("Not a camera this screen was sent", HTTPStatus.FORBIDDEN)
        try:
            image = await camera.async_get_image(request.app[KEY_HASS], entity_id)
        except HomeAssistantError as err:
            return self.json_message(f"Camera unavailable: {err}", HTTPStatus.BAD_GATEWAY)
        return web.Response(
            body=image.content,
            content_type=image.content_type,
            headers={"Cache-Control": "no-store"},
        )


class CameraStreamView(_ScreenView):
    """Moving pictures (multipart JPEG, each part with a Content-Length).

    Live video when the camera has a video stream (see live.py); otherwise, or if that fails,
    a fresh snapshot every FRAME_INTERVAL. Snapshots also fill the seconds a camera takes to
    start its video. Screens can't tell the two apart.
    """

    url = URL_CAMERA_STREAM
    name = "api:lookout:camera_stream"

    async def get(self, request: web.Request, entity_id: str) -> web.StreamResponse:
        screen = self._authorize(request, "a camera stream")
        if isinstance(screen, web.Response):
            return screen
        if not CAMERA_ID.match(entity_id) or not screen.may_view(entity_id):
            return self.json_message("Not a camera this screen was sent", HTTPStatus.FORBIDDEN)
        hass = request.app[KEY_HASS]
        hub = _hub(hass)
        response = web.StreamResponse(
            headers={
                "Content-Type": "multipart/x-mixed-replace;boundary=frame",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            }
        )
        await response.prepare(request)
        end = time.monotonic() + STREAM_MAX
        # A screen showing several cameras at once (a grid) may ask for fewer pictures a second.
        try:
            max_fps = int(request.query.get("max_fps", "0"))
        except ValueError:
            max_fps = 0
        min_gap = 1 / max_fps if 0 < max_fps <= 30 else 0.0
        sent_at = 0.0

        def allowed() -> bool:
            # Stops when the screen disconnects, is removed, or may no longer view the camera.
            return (
                time.monotonic() < end
                and hub.screens.get(screen.screen_id) is screen
                and screen.may_view(entity_id)
            )

        async def snapshot(pace: bool = True) -> None:
            """One fresh still; with pace, then wait out the rest of FRAME_INTERVAL."""
            started = time.monotonic()
            try:
                image = await camera.async_get_image(hass, entity_id)
            except HomeAssistantError:
                await asyncio.sleep(1)
                return
            await _write_part(response, image.content_type, image.content)
            if pace:
                await asyncio.sleep(max(0.0, FRAME_INTERVAL - (time.monotonic() - started)))

        feed: LiveFeed | None = await hub.live.get(entity_id)
        hub.stream_opened(screen)
        try:
            while allowed():
                if feed is None:
                    await snapshot()
                    # Live video again once the camera's retry time has come (and it works).
                    feed = await hub.live.get(entity_id)
                    continue
                feed.viewers += 1
                try:
                    last = 0
                    while allowed():
                        if last:
                            got = await feed.next_frame(last, LIVE_IDLE)
                        else:
                            # Video not started yet: a fresh still now, then wait for video for
                            # the rest of FRAME_INTERVAL (stills twice a second until it comes).
                            started = time.monotonic()
                            got = await feed.next_frame(0, 0)  # already running (warm)?
                            if got is None and feed.running and not feed.failed:
                                await snapshot(pace=False)
                                got = await feed.next_frame(
                                    0, FRAME_INTERVAL - (time.monotonic() - started)
                                )
                        if got is not None:
                            last, jpeg = got
                            now = time.monotonic()
                            if min_gap and now - sent_at < min_gap * 0.9:
                                continue  # fewer pictures a second asked for: skip this one
                            sent_at = now
                            await _write_part(response, "image/jpeg", jpeg)
                        elif feed.running and not feed.failed:
                            if last:
                                await snapshot()  # the video stalled: a fresh still meanwhile
                        else:
                            break
                finally:
                    feed.viewers -= 1
                    feed.keep(LIVE_LINGER)
                # The feed ended: start it again if it had been working, else snapshots.
                feed = await hub.live.get(entity_id) if feed.gave_pictures else None
        except ConnectionResetError:
            pass
        finally:
            hub.stream_closed(screen)
        return response


class LightView(_ScreenView):
    """Switches a camera's own light (OK held on the screen). Answers whether it's now on."""

    url = URL_LIGHT
    name = "api:lookout:light"

    async def post(self, request: web.Request, entity_id: str) -> web.Response:
        screen = self._authorize(request, "a camera light")
        if isinstance(screen, web.Response):
            return screen
        if not CAMERA_ID.match(entity_id) or not screen.may_view(entity_id):
            return self.json_message("Not a camera this screen was sent", HTTPStatus.FORBIDDEN)
        try:
            on = await _hub(request.app[KEY_HASS]).toggle_light(screen, entity_id)
        except HomeAssistantError as err:
            return self.json_message(f"Couldn't switch the light: {err}", HTTPStatus.BAD_GATEWAY)
        if on is None:
            return self.json_message("This camera has no light", HTTPStatus.NOT_FOUND)
        return self.json({"on": on})


class SnoozeView(_ScreenView):
    """Back held on a popup that was sent with a snooze timer: starts that timer."""

    url = URL_SNOOZE
    name = "api:lookout:snooze"

    async def post(self, request: web.Request, popup: str) -> web.Response:
        screen = self._authorize(request, "a snooze")
        if isinstance(screen, web.Response):
            return screen
        try:
            text = await _hub(request.app[KEY_HASS]).snooze(screen, int(popup))
        except ValueError:
            text = None
        except HomeAssistantError as err:
            return self.json_message(f"Couldn't snooze: {err}", HTTPStatus.BAD_GATEWAY)
        if text is None:
            return self.json_message("That popup can't be snoozed", HTTPStatus.NOT_FOUND)
        return self.json({"snoozed": text})


async def _write_part(response: web.StreamResponse, content_type: str, body: bytes) -> None:
    head = (
        f"--frame\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode()
    await response.write(head + body + b"\r\n")


VIEWS = (JoinView, JoinStatusView, EventsView, CameraView, CameraStreamView, LightView, SnoozeView)
