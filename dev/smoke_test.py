"""End-to-end test of Lookout against the throwaway Home Assistant started by dev/run.sh.

Plays the part of a TV: pairs, gets confirmed in Home Assistant, listens for popups, fetches
camera pictures, and checks what it must not be able to do. Run with the venv's Python:
    .venv/bin/python dev/smoke_test.py
"""

from __future__ import annotations

import asyncio
import json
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
              and popup.get("title") == "Doorbell" and popup.get("pause") is True and popup.get("seconds") == 30,
              f"Popup pushed to the screen in {ms:.0f} ms")
        check(resp.get("service_response", resp).get("shown_on") == ["Living-room TV"], "Action reports where it was shown")

        K = {"X-Lookout-Key": key}
        async with s.get(f"{BASE}/api/lookout/camera/camera.front_door", headers=K) as r:
            body = await r.read()
            check(r.status == 200 and body[:2] == b"\xff\xd8", f"Screen fetches the camera picture ({len(body)} bytes JPEG)")
        async with s.get(f"{BASE}/api/lookout/camera/camera.front_door/stream", headers=K) as r:
            frames, t1 = 0, time.monotonic()
            while frames < 4:
                line = await r.content.readline()
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":")[1])
                    await r.content.readline()
                    data = await r.content.readexactly(n)
                    frames += data[:2] == b"\xff\xd8"
            fps = frames / (time.monotonic() - t1)
            check(frames == 4, f"Refreshing stream works (~{fps:.1f} pictures a second)")

        # 6. Things a screen must not be able to do.
        async with s.get(f"{BASE}/api/lookout/camera/camera.garden", headers=K) as r:
            check(r.status == 403, "A camera it wasn't sent is refused")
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
        check(hello.get("cameras") == [{"id": "camera.garden", "name": "Garden"},
                                       {"id": "camera.front_door", "name": "Front door"}]
              and hello.get("seconds") == 20, "Reconnected screen gets its cameras, in order, with names")
        for cam in ("camera.garden", "camera.front_door"):
            async with s.get(f"{BASE}/api/lookout/camera/{cam}", headers=K) as r:
                check(r.status == 200, f"Screen may now show {cam} on request")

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

    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
