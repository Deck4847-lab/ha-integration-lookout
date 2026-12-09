"""End-to-end test of Lookout against the throwaway Home Assistant started by dev/run.sh.

Plays the part of a TV: pairs, gets confirmed in Home Assistant, listens for popups, fetches
camera pictures, and checks what it must not be able to do. Run with the venv's Python:
    .venv/bin/python dev/smoke_test.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid

import aiohttp

BASE = "http://127.0.0.1:8124"
CLIENT_ID = f"{BASE}/"
results: list[tuple[bool, str]] = []


def check(ok: bool, what: str) -> None:
    results.append((ok, what))
    print(("PASS " if ok else "FAIL ") + what)


async def wait_for_ha(s: aiohttp.ClientSession) -> None:
    for _ in range(180):
        try:
            async with s.get(f"{BASE}/api/onboarding") as r:
                if r.status == 200:
                    return
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(1)
    raise SystemExit("Home Assistant didn't start")


async def login(s: aiohttp.ClientSession) -> str:
    async with s.post(
        f"{BASE}/api/onboarding/users",
        json={"client_id": CLIENT_ID, "name": "Test", "username": "test",
              "password": "test-password-123", "language": "en"},
    ) as r:
        code = (await r.json())["auth_code"]
    async with s.post(
        f"{BASE}/auth/token",
        data={"grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID},
    ) as r:
        return (await r.json())["access_token"]


def jpeg_width(data: bytes) -> int:
    """Width from a JPEG's frame header (live test frames are 800 wide, snapshots 640)."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return 0
        marker, size = data[i + 1], int.from_bytes(data[i + 2 : i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7 : i + 9], "big")
        i += 2 + size
    return 0


def ffmpeg_viewers() -> int:
    """Lookout's ffmpeg processes reading the fake Front door camera's video."""
    n = 0
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read()
        except OSError:
            continue
        n += b"8554/live.ts" in cmd and b"mpjpeg" in cmd
    return n


class Sse:
    """Reads Lookout's event stream as the TV would."""

    def __init__(self, s: aiohttp.ClientSession, key: str) -> None:
        self.s, self.key = s, key
        self.resp: aiohttp.ClientResponse | None = None

    async def open(self) -> int:
        self.resp = await self.s.get(f"{BASE}/api/lookout/events", headers={"X-Lookout-Key": self.key},
                                     timeout=aiohttp.ClientTimeout(total=None, sock_read=60))
        return self.resp.status

    async def next(self, timeout: float = 10) -> dict:
        assert self.resp is not None
        async def read() -> dict:
            while True:
                line = (await self.resp.content.readline()).decode()
                if line == "":
                    return {"type": "<closed>"}
                if line.startswith("data: "):
                    return json.loads(line[6:])
        return await asyncio.wait_for(read(), timeout)

    def close(self) -> None:
        if self.resp is not None:
            self.resp.close()


async def main() -> None:
    async with aiohttp.ClientSession() as s:
        await wait_for_ha(s)
        token = await login(s)
        H = {"Authorization": f"Bearer {token}"}

        async def flow(path: str, body: dict) -> dict:
            async with s.post(f"{BASE}/api/config/config_entries/{path}", json=body, headers=H) as r:
                return await r.json()

        async def call(service: str, data: dict) -> tuple[int, dict]:
            async with s.post(f"{BASE}/api/services/lookout/{service}?return_response", json=data, headers=H) as r:
                return r.status, (await r.json() if r.content_type == "application/json" else {})

        async def state(entity: str) -> str | None:
            async with s.get(f"{BASE}/api/states/{entity}", headers=H) as r:
                return (await r.json())["state"] if r.status == 200 else None

        async def progress() -> list[dict]:
            """Discovered/in-progress flows (websocket only)."""
            async with s.ws_connect(f"{BASE}/api/websocket") as ws:
                await ws.receive_json()
                await ws.send_json({"type": "auth", "access_token": token})
                await ws.receive_json()
                await ws.send_json({"id": 1, "type": "config_entries/flow/progress"})
                msg = await ws.receive_json()
            return [x for x in msg["result"] if x["handler"] == "lookout"]

        async def entries() -> list[dict]:
            async with s.get(f"{BASE}/api/config/config_entries/entry?domain=lookout", headers=H) as r:
                return await r.json()

        # 1. Add Lookout (the hub) by hand, like Settings → Add integration.
        f = await flow("flow", {"handler": "lookout"})
        check(f.get("step_id") == "user", "Add integration shows Lookout's start form")
        f = await flow(f"flow/{f['flow_id']}", {})
        check(f.get("type") == "create_entry", "Lookout hub entry created")
        f = await flow("flow", {"handler": "lookout"})
        check(f.get("reason") == "already_configured", "Adding Lookout twice is refused")

        # 2. A TV asks to pair.
        screen_id = uuid.uuid4().hex
        async def join(sid: str) -> tuple[int, dict]:
            async with s.post(f"{BASE}/api/lookout/join",
                              json={"screen_id": sid, "name": "Living-room TV", "model": "Philips 65PUS8204"}) as r:
                return r.status, await r.json()
        st, j = await join(screen_id)
        check(st == 200 and len(j.get("code", "")) == 7, f"Pairing request accepted, code {j.get('code')}")

        async def status(req: dict) -> tuple[int, dict]:
            async with s.get(f"{BASE}/api/lookout/join/{req['request']}", headers={"X-Lookout-Join": req["secret"]}) as r:
                return r.status, await r.json()
        st, js = await status(j)
        check(js.get("status") == "pending", "Before confirming, the screen is told: pending")
        async with s.get(f"{BASE}/api/lookout/join/{j['request']}", headers={"X-Lookout-Join": "wrong"}) as r:
            check(r.status == 404, "Pairing status with the wrong secret reveals nothing")

        # 3. It shows up under Discovered in Home Assistant, with the same code.
        await asyncio.sleep(0.5)
        flows = await progress()
        check(len(flows) == 1 and flows[0]["context"]["source"] == "integration_discovery",
              "Screen appears as a discovered device in Home Assistant")
        async with s.get(f"{BASE}/api/config/config_entries/flow/{flows[0]['flow_id']}", headers=H) as r:
            form = await r.json()
        check(form.get("description_placeholders", {}).get("code") == j["code"],
              "The confirm card shows the same code as the screen")
        f = await flow(f"flow/{flows[0]['flow_id']}", {})
        check(f.get("type") == "create_entry" and f.get("title") == "Living-room TV", "Confirmed: screen paired")

        st, js = await status(j)
        key = js.get("key", "")
        check(js.get("status") == "approved" and len(key) > 30, "Screen collects its key")
        st, js = await status(j)
        check(st == 404, "The key can only be collected once")

        # 4. The TV connects and waits for popups.
        sse = Sse(s, key)
        check(await sse.open() == 200, "Event connection opens with the key")
        hello = await sse.next()
        check(hello.get("type") == "hello" and hello.get("cameras") == [], "Screen is greeted (no on-request cameras yet)")
        await asyncio.sleep(0.3)
        sensor = "binary_sensor.living_room_tv_connected"
        check(await state(sensor) == "on", "'Connected' sensor turns on")

        # 5. The doorbell rings.
        t0 = time.monotonic()
        st, resp = await call("show_camera", {"camera": "camera.front_door", "title": "Doorbell", "pause": True})
        popup = await sse.next()
        ms = (time.monotonic() - t0) * 1000
        check(popup.get("type") == "popup" and popup.get("camera") == "camera.front_door"
              and popup.get("title") == "Doorbell" and popup.get("pause") is True and popup.get("seconds") == 30
              and popup.get("light") is True and "snooze" not in popup,
              f"Popup pushed to the screen in {ms:.0f} ms")
        check(resp.get("service_response", resp).get("shown_on") == ["Living-room TV"], "Action reports where it was shown")

        K = {"X-Lookout-Key": key}

        async def frames(cam: str, count: int, timeout: float = 15) -> tuple[float, float]:
            """Reads `count` pictures of a camera's stream: (seconds to the first, pictures a second after)."""
            first, _, _, fps, _ = await watch(cam, count, timeout)
            return first, fps

        async def watch(cam: str, live: int, timeout: float = 15, query: str = "") -> tuple[float, float, int, float, float]:
            """Reads a stream until `live` live (800-wide) pictures came. Returns seconds to the first
            picture, seconds to the first live one, stills before it, live pictures a second, and
            the longest gap between stills (or with snapshot-only cameras, all pictures count)."""
            async with s.get(f"{BASE}/api/lookout/camera/{cam}/stream{query}", headers=K) as r:
                t0 = time.monotonic()
                first = first_live = -1.0
                stills, n, gap, last_still = 0, 0, 0.0, t0
                while n < live:
                    line = await asyncio.wait_for(r.content.readline(), timeout)
                    if not line.lower().startswith(b"content-length:"):
                        continue
                    size = int(line.split(b":")[1])
                    await r.content.readline()
                    data = await r.content.readexactly(size)
                    now = time.monotonic()
                    if first < 0:
                        first = now
                    if jpeg_width(data) == 640 and cam == "camera.front_door":
                        stills += 1
                        gap = max(gap, now - last_still)
                        last_still = now
                        continue
                    n += 1
                    if n == 1:
                        first_live = now
                fps = (n - 1) / max(0.001, time.monotonic() - first_live)
                return first - t0, first_live - t0, stills, fps, gap

        async with s.get(f"{BASE}/api/lookout/camera/camera.front_door", headers=K) as r:
            body = await r.read()
            check(r.status == 200 and body[:2] == b"\xff\xd8", f"Screen fetches the camera picture ({len(body)} bytes JPEG)")
        # The popup already started the camera's video, which takes ~2.5 s to give its first frame:
        # snapshots twice a second until then, then every frame the camera sends (15 a second).
        first, live_at, stills, fps, gap = await watch("camera.front_door", 45)
        check(first < 1, f"Stream starts at once ({first:.2f} s)")
        check(stills >= 2 and gap < 1, f"Snapshots while the video starts ({stills}, at most {gap:.2f} s apart)")
        check(live_at < 4, f"Live video takes over after {live_at:.1f} s")
        check(13.5 <= fps <= 16, f"Live: {fps:.1f} pictures a second, no repeated frames (camera sends 15)")
        viewers = [asyncio.create_task(frames("camera.front_door", 30)) for _ in range(2)]
        await asyncio.sleep(1.2)
        running = ffmpeg_viewers()
        both = await asyncio.gather(*viewers)
        check(running == 1 and all(13.5 <= f <= 16 for _, f in both) and all(t < 0.2 for t, _ in both),
              f"Two screens on one running feed: live at once, one ffmpeg ({running}; {both[0][1]:.1f} and {both[1][1]:.1f} a second)")

        # The camera's video drops mid-popup (killed, like a network cut; the fake camera restarts
        # it at once): stills meanwhile, live again by itself, and the log says what happened.
        async def cut_video() -> None:
            await asyncio.sleep(2)
            proc = await asyncio.create_subprocess_exec("pkill", "-9", "-f", "[l]isten 1 http://127.0.0.1:8554")
            await proc.wait()
        cut = asyncio.create_task(cut_video())
        t_cut = time.monotonic()
        await watch("camera.front_door", 100, timeout=10)
        took = time.monotonic() - t_cut
        await cut
        with open("dev/config/home-assistant.log", encoding="utf-8") as f:
            log = f.read()
        check("camera.front_door: the camera ended its video" in log and "not-a-real-secret" not in log,
              "A camera dropping its video is logged (without its login)")
        check(took < 25, f"…and the popup gets live video back by itself (100 live pictures in {took:.0f} s)")

        # A grid of cameras on the screen may ask for fewer pictures a second.
        _, _, _, fps, _ = await watch("camera.front_door", 15, query="?max_fps=5")
        check(4.3 <= fps <= 5.7, f"A stream can ask for fewer pictures a second ({fps:.1f}, asked for 5)")

        # The camera's light: OK held on the screen switches it. Lookout turns a light it switched
        # on off a few seconds after the screen closes its last camera (not when it flips away and back).
        async def hold_stream(cam: str, seconds: float) -> None:
            async with s.get(f"{BASE}/api/lookout/camera/{cam}/stream", headers=K) as r:
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    await asyncio.wait_for(r.content.read(65536), 5)

        async def light(cam: str) -> tuple[int, dict]:
            async with s.post(f"{BASE}/api/lookout/camera/{cam}/light", headers=K) as r:
                return r.status, await r.json()

        FLOOD, LED = "light.front_door_floodlight", "light.front_door_status_led"
        viewing = asyncio.create_task(hold_stream("camera.front_door", 4))
        await asyncio.sleep(0.5)
        st, j = await light("camera.front_door")
        check(st == 200 and j == {"on": True} and await state(FLOOD) == "on" and await state(LED) == "off",
              "Holding OK turns the camera's floodlight on (not its status LED)")
        st, j = await light("camera.front_door")
        check(j == {"on": False} and await state(FLOOD) == "off", "…and holding it again turns it off")
        await light("camera.front_door")
        await viewing
        await asyncio.sleep(2)
        viewing = asyncio.create_task(hold_stream("camera.front_door", 7))  # flipped back
        await asyncio.sleep(5)
        check(await state(FLOOD) == "on", "Flipping away and back keeps the light on")
        await viewing
        t_closed = time.monotonic()
        while await state(FLOOD) == "on" and time.monotonic() - t_closed < 10:
            await asyncio.sleep(0.25)
        off_after = time.monotonic() - t_closed
        check(await state(FLOOD) == "off" and 4 <= off_after <= 7,
              f"The light turns off once the screen closes its cameras ({off_after:.1f} s after)")
        async with s.post(f"{BASE}/api/services/light/turn_on", json={"entity_id": FLOOD}, headers=H) as r:
            pass
        await hold_stream("camera.front_door", 1)
        await asyncio.sleep(7)
        check(await state(FLOOD) == "on", "A light switched on elsewhere (an automation) is left alone")
        async with s.post(f"{BASE}/api/services/light/turn_off", json={"entity_id": FLOOD}, headers=H) as r:
            pass

        # 6. Things a screen must not be able to do.
        async with s.get(f"{BASE}/api/lookout/camera/camera.garden", headers=K) as r:
            check(r.status == 403, "A camera it wasn't sent is refused")
        async with s.post(f"{BASE}/api/lookout/camera/camera.garden/light", headers=K) as r:
            check(r.status == 403, "…and so is its light")
        async with s.post(f"{BASE}/api/lookout/snooze/{popup['popup']}", headers=K) as r:
            check(r.status == 404, "A popup sent without a snooze timer can't start one")
        async with s.get(f"{BASE}/api/lookout/camera/camera.front_door", headers={"X-Lookout-Key": "nope"}) as r:
            check(r.status == 401, "A wrong key is refused")
        async with s.get(f"{BASE}/api/states", headers={"Authorization": f"Bearer {key}"}) as r:
            check(r.status == 401, "The screen's key is useless for the rest of Home Assistant")

        # 7. Close action.
        await call("close_popup", {})
        check((await sse.next()).get("type") == "close", "Close action reaches the screen")

        # 8. On-request cameras (remote button; Left/Right flips): set them in the screen's options.
        entry = next(e for e in await entries() if e["title"] == "Living-room TV")
        f = await flow("options/flow", {"handler": entry["entry_id"]})
        check(f.get("step_id") == "init", "Screen has a settings page")
        f = await flow(f"options/flow/{f['flow_id']}", {"cameras": ["camera.garden", "camera.front_door"], "seconds": 20})
        check(f.get("type") == "create_entry", "Settings saved")
        bye = await sse.next()
        check(bye.get("type") in ("bye", "<closed>"), "Screen is told to reconnect after a settings change")
        sse.close()
        await asyncio.sleep(0.5)
        sse = Sse(s, key)
        await sse.open()
        hello = await sse.next()
        check(hello.get("cameras") == [{"id": "camera.garden", "name": "Garden", "light": False},
                                       {"id": "camera.front_door", "name": "Front door", "light": True}]
              and hello.get("seconds") == 20,
              "Reconnected screen gets its cameras, in order, with names and lights (Garden, not 'Garden Fluent')")
        for cam in ("camera.garden", "camera.front_door"):
            async with s.get(f"{BASE}/api/lookout/camera/{cam}", headers=K) as r:
                check(r.status == 200, f"Screen may now show {cam} on request")
        st, _ = await light("camera.garden")
        check(st == 404, "A camera without a light says so")
        first, fps = await frames("camera.garden", 5)
        check(1.5 <= fps <= 2.5, f"A camera without video gets snapshots instead ({fps:.1f} a second)")
        await call("show_camera", {"camera": "camera.broken_video"})
        await sse.next()
        first, fps = await frames("camera.broken_video", 3, timeout=20)
        check(first < 8, f"Video that won't start falls back to snapshots (first picture after {first:.1f} s)")
        await asyncio.sleep(1)
        with open("dev/config/home-assistant.log", encoding="utf-8") as f:
            log = f.read()
        check("camera.broken_video gave no pictures" in log and "not-a-real-secret" not in log,
              "The failure is logged without the camera's login")

        # 9. Re-pairing the same screen gives a new key; the old one stops working.
        st, j2 = await join(screen_id)
        await asyncio.sleep(0.5)
        fl = await progress()
        f = await flow(f"flow/{fl[0]['flow_id']}", {})
        check(f.get("reason") == "repaired", "Pairing the same screen again updates it (no duplicate)")
        st, js = await status(j2)
        new_key = js.get("key", "")
        check(len(await entries()) == 2, "Still one hub + one screen")
        await asyncio.sleep(0.5)
        async with s.get(f"{BASE}/api/lookout/camera/camera.garden", headers=K) as r:
            check(r.status == 401, "Old key stops working after re-pairing")
        async with s.get(f"{BASE}/api/lookout/camera/camera.garden", headers={"X-Lookout-Key": new_key}) as r:
            check(r.status == 200, "New key works")
        sse.close()

        # 10. Removing the screen in Home Assistant cuts it off.
        sse = Sse(s, new_key)
        await sse.open()
        await sse.next()
        async with s.delete(f"{BASE}/api/config/config_entries/entry/{entry['entry_id']}", headers=H) as r:
            check(r.status == 200, "Screen removed in Home Assistant")
        ev = await sse.next()
        check(ev.get("type") in ("bye", "<closed>"), "Its connection is ended")
        async with s.get(f"{BASE}/api/lookout/events", headers={"X-Lookout-Key": new_key}) as r:
            check(r.status == 401, "A removed screen can't reconnect")
        sse.close()

        # 11. Flooding the pairing endpoint is limited (5 requests per 10 minutes per address).
        codes = []
        for _ in range(4):
            st, _ = await join(uuid.uuid4().hex)
            codes.append(st)
        check(codes[-1] == 429, f"Pairing requests are rate-limited (statuses {codes})")

    for _ in range(30):  # the last viewer left a while ago; feeds linger 10 s
        if ffmpeg_viewers() == 0:
            break
        await asyncio.sleep(0.5)
    check(ffmpeg_viewers() == 0, "Live feeds stop once nobody watches")

    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
