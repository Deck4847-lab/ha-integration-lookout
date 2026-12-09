"""Live camera feeds: a camera's video turned into JPEG pictures, as fast as the camera sends them.

Home Assistant's own still-picture stream (what Lookout used alone before) asks the camera for a
new snapshot every half second: two pictures a second at best. For cameras that offer a video
stream, Lookout instead runs Home Assistant's ffmpeg on that stream and passes every frame on.

- The stream address (which usually holds the camera's login) stays inside Home Assistant; screens
  only ever get JPEG pictures, with their own Lookout key.
- One ffmpeg per camera, however many screens watch it.
- A popup starts the camera's feed straight away (before the screen asks), so the first live
  picture is often ready by the time the screen wants it.
- Anything that goes wrong (no video stream, ffmpeg can't connect) just means no live feed: the
  web view then falls back to snapshots.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Callable

from homeassistant.components import camera
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    LIVE_IDLE,
    LIVE_MAX_FPS,
    LIVE_MAX_WIDTH,
    LIVE_QUALITY,
    LIVE_RETRY_AFTER,
    LIVE_RETRY_FIRST,
    LIVE_WARM,
)

_LOGGER = logging.getLogger(__name__)

# Stream addresses carry logins (rtsp://user:password@host/…): never let one reach the log.
_LOGIN = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s]*@")
_PASSWORD_PARAM = re.compile(r"(?i)\b(password|passwd|pwd|token|user|username)=[^&\s]+")
MAX_FRAME = 8 * 1024 * 1024
WARN_EVERY = 3600  # a camera whose video keeps failing: one warning an hour, the rest debug
_last_warning: dict[tuple[str, str], float] = {}


def _level(entity_id: str, kind: str) -> int:
    """WARNING the first time in an hour for this camera and kind of trouble, else DEBUG."""
    now = time.monotonic()
    if now - _last_warning.get((entity_id, kind), -WARN_EVERY) >= WARN_EVERY:
        _last_warning[(entity_id, kind)] = now
        return logging.WARNING
    return logging.DEBUG


def redact(text: str) -> str:
    """Remove logins from anything ffmpeg says before it's logged."""
    return _PASSWORD_PARAM.sub(r"\1=***", _LOGIN.sub(r"\1***@", text))


class LiveFeed:
    """One camera's live pictures, shared by every screen showing it."""

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str,
        source: str,
        on_nothing: Callable[[str], None],
        on_working: Callable[[str], None],
    ) -> None:
        self.hass = hass
        self._on_nothing = on_nothing
        self._on_working = on_working
        self.entity_id = entity_id
        self._source = source
        self.frame: bytes | None = None  # the newest picture
        self.seq = 0  # bumped for every new picture
        self.failed = False  # ffmpeg ended before (or instead of) giving pictures
        self.viewers = 0
        self._keep_until = 0.0
        self._changed = asyncio.Condition()
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._frames = 0
        self._started = 0.0
        self._stderr = bytearray()

    @property
    def gave_pictures(self) -> bool:
        return self._frames > 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def keep(self, seconds: float) -> None:
        """Keep the feed going this long even if nobody watches (a popup is on its way)."""
        self._keep_until = max(self._keep_until, time.monotonic() + seconds)

    def start(self) -> None:
        if not self.running:
            self.failed = False
            self._task = self.hass.async_create_background_task(
                self._run(), f"lookout live feed {self.entity_id}"
            )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._kill()

    async def next_frame(self, after: int, timeout: float) -> tuple[int, bytes] | None:
        """The first picture newer than `after`; None if the feed failed or nothing came in time."""
        async with self._changed:
            if not (self.seq > after or self.failed):
                if timeout <= 0:
                    return None
                try:
                    await asyncio.wait_for(
                        self._changed.wait_for(lambda: self.seq > after or self.failed), timeout
                    )
                except TimeoutError:
                    return None
            if self.seq > after and self.frame is not None:
                return self.seq, self.frame
            return None

    def _args(self) -> list[str]:
        args = ["-hide_banner", "-loglevel", "error", "-nostdin"]
        if self._source.lower().startswith("rtsp"):
            args += ["-rtsp_transport", "tcp"]
        args += [
            # start fast and stay close to real time
            "-fflags", "nobuffer",
            "-flags", "low_delay",
            "-probesize", "500000",
            "-analyzeduration", "500000",
            "-i", self._source,
            "-an", "-sn", "-dn",
            "-vf", f"scale='min({LIVE_MAX_WIDTH},iw)':-2",
            "-c:v", "mjpeg",
            "-q:v", str(LIVE_QUALITY),
            # every frame as it arrives: never repeat frames to fill a rate the camera claims
            "-fps_mode", "passthrough",
            "-f", "mpjpeg",
            "pipe:1",
        ]  # fmt: skip
        return args

    async def _run(self) -> None:
        binary = get_ffmpeg_manager(self.hass).binary
        self._started = time.monotonic()
        self._frames = 0
        last_published = 0.0
        drain: asyncio.Task[None] | None = None
        stopped = False
        dropped = False  # the video ended without Lookout stopping it
        try:
            self._proc = await asyncio.create_subprocess_exec(
                binary,
                *self._args(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert self._proc.stdout is not None and self._proc.stderr is not None
            drain = asyncio.ensure_future(self._drain(self._proc.stderr))
            reader = self._proc.stdout
            while True:
                if self.viewers == 0 and time.monotonic() > self._keep_until:
                    _LOGGER.debug("Live feed %s: nobody watching, stopping", self.entity_id)
                    break
                frame = await asyncio.wait_for(_read_part(reader), LIVE_IDLE)
                if frame is None:
                    dropped = True
                    break
                self._frames += 1
                if self._frames == 1:
                    self._on_working(self.entity_id)
                    _LOGGER.debug(
                        "Live feed %s: first picture after %.1f s",
                        self.entity_id,
                        time.monotonic() - self._started,
                    )
                now = time.monotonic()
                if now - last_published < 1 / LIVE_MAX_FPS:
                    continue  # faster than any screen needs
                last_published = now
                async with self._changed:
                    self.frame = frame
                    self.seq += 1
                    self._changed.notify_all()
        except asyncio.CancelledError:
            stopped = True  # Home Assistant is stopping
            raise
        except asyncio.IncompleteReadError:
            dropped = True  # ffmpeg ended in the middle of a picture
        except TimeoutError:
            if self._frames:
                _LOGGER.warning("Live feed %s: the camera stopped sending video", self.entity_id)
        except (OSError, ValueError) as err:
            _LOGGER.warning("Live feed %s: couldn't run ffmpeg: %s", self.entity_id, err)
        finally:
            proc_code: int | None = None
            if dropped and self._proc is not None:
                # Let ffmpeg finish: its exit code and last words say why the video ended.
                with contextlib.suppress(Exception):
                    proc_code = await asyncio.wait_for(self._proc.wait(), 2)
                if drain is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(asyncio.shield(drain), 1)
            await self._kill()
            if drain is not None:
                drain.cancel()
            if stopped:
                pass
            elif self._frames == 0:
                self._on_nothing(self.entity_id)
                message = redact(bytes(self._stderr).decode(errors="replace")).strip()
                _LOGGER.log(
                    _level(self.entity_id, "nothing"),
                    "Live feed %s gave no pictures, using snapshots for now%s",
                    self.entity_id,
                    f": {message[-300:]}" if message else "",
                )
            else:
                if dropped:
                    self._log_drop(proc_code)
                seconds = max(0.1, time.monotonic() - self._started)
                _LOGGER.debug(
                    "Live feed %s ended: %d pictures in %.0f s (%.1f a second)",
                    self.entity_id,
                    self._frames,
                    seconds,
                    self._frames / seconds,
                )
            async with self._changed:
                self.failed = True
                self._changed.notify_all()

    def _log_drop(self, code: int | None) -> None:
        """The camera's video ended by itself (a screen may have been watching): say why."""
        message = redact(bytes(self._stderr).decode(errors="replace")).strip()
        _LOGGER.log(
            _level(self.entity_id, "drop"),
            "Live feed %s: the camera ended its video after %d pictures (ffmpeg exit %s)%s. "
            "Screens get snapshots until it's back",
            self.entity_id,
            self._frames,
            code,
            f": {message[-300:]}" if message else ", no message",
        )

    async def _drain(self, stderr: asyncio.StreamReader) -> None:
        """Keep reading ffmpeg's messages (a full pipe would stall it); remember the last few."""
        while chunk := await stderr.read(4096):
            self._stderr += chunk
            del self._stderr[:-2048]

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)


async def _read_part(reader: asyncio.StreamReader) -> bytes | None:
    """One picture from ffmpeg's multipart output (headers with a Content-length, then JPEG)."""
    length = -1
    in_headers = False
    while True:
        line = await reader.readline()
        if not line:
            return None  # ffmpeg ended
        text = line.strip()
        if not text:
            if in_headers:
                break
            continue
        if text.startswith(b"--"):
            in_headers = True
            continue
        in_headers = True
        name, _, value = text.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    if not 0 < length <= MAX_FRAME:
        raise ValueError("ffmpeg sent a picture without a usable length")
    return await reader.readexactly(length)


class LiveFeeds:
    """Every camera's live feed, started on demand and stopped when nobody watches."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._feeds: dict[str, LiveFeed] = {}
        self._no_video: dict[str, float] = {}  # camera → when to try its video again
        self._failures: dict[str, int] = {}  # failed starts in a row

    async def get(self, entity_id: str, warm: float = 0) -> LiveFeed | None:
        """The camera's running feed (started if needed), or None if it has no usable video."""
        feed = self._feeds.get(entity_id)
        if feed is not None and feed.running:
            if warm:
                feed.keep(warm)
            return feed
        if self._no_video.get(entity_id, 0) > time.monotonic():
            return None
        try:
            cam = camera.get_camera_from_entity_id(self.hass, entity_id)
            if not cam.supported_features & camera.CameraEntityFeature.STREAM:
                self._no_video[entity_id] = time.monotonic() + LIVE_RETRY_AFTER
                return None
            source = await cam.stream_source()
        except HomeAssistantError:
            return None
        if not source:
            self._no_video[entity_id] = time.monotonic() + LIVE_RETRY_AFTER
            return None
        # Another screen may have started it while the stream address was being looked up.
        feed = self._feeds.get(entity_id)
        if feed is not None and feed.running:
            feed.keep(warm)
            return feed
        feed = LiveFeed(self.hass, entity_id, source, self.gave_nothing, self.working)
        feed.keep(max(warm, LIVE_WARM))
        self._feeds[entity_id] = feed
        feed.start()
        return feed

    def warm(self, entity_id: str) -> None:
        """A popup was just sent: get the camera's video going before the screen asks."""
        self.hass.async_create_background_task(
            self.get(entity_id, LIVE_WARM), f"lookout warm {entity_id}"
        )

    def gave_nothing(self, entity_id: str) -> None:
        """The feed failed before its first picture: snapshots for a while, longer each time."""
        failures = self._failures.get(entity_id, 0)
        self._failures[entity_id] = failures + 1
        wait = min(LIVE_RETRY_AFTER, LIVE_RETRY_FIRST * 2**failures)
        self._no_video[entity_id] = time.monotonic() + wait

    def working(self, entity_id: str) -> None:
        """The camera's video gave a picture: a later failure is retried quickly again."""
        self._failures.pop(entity_id, None)
        self._no_video.pop(entity_id, None)

    async def stop_all(self) -> None:
        feeds = list(self._feeds.values())
        self._feeds.clear()
        await asyncio.gather(*(f.stop() for f in feeds), return_exceptions=True)
