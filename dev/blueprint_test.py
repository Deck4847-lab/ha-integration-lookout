"""Test of the doorbell blueprint against the throwaway Home Assistant (dev/run.sh).

A fake doorbell (switches standing in for the button and person sensors) drives an automation made
from blueprints/automation/lookout/doorbell_popups.yaml with short times: at most one person popup
a minute, pause after 3 within 1 minute, for 1 minute. A paired screen records the popups.
    .venv/bin/python dev/blueprint_test.py
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid

import aiohttp

from smoke_test import BASE, Sse, check, login, results, wait_for_ha


async def main() -> None:
    async with aiohttp.ClientSession() as s:
        await wait_for_ha(s)
        token = await login(s)
        H = {"Authorization": f"Bearer {token}"}

        async def flow(path: str, body: dict) -> dict:
            async with s.post(f"{BASE}/api/config/config_entries/{path}", json=body, headers=H) as r:
                return await r.json()

        async def service(domain: str, name: str, data: dict) -> None:
            async with s.post(f"{BASE}/api/services/{domain}/{name}", json=data, headers=H) as r:
                assert r.status == 200, (domain, name, r.status, await r.text())

        async def state(entity: str) -> dict:
            async with s.get(f"{BASE}/api/states/{entity}", headers=H) as r:
                return await r.json()

        async def press(which: str) -> None:
            await service("input_boolean", "turn_on", {"entity_id": f"input_boolean.test_{which}"})
            await asyncio.sleep(0.5)
            await service("input_boolean", "turn_off", {"entity_id": f"input_boolean.test_{which}"})

        # Lookout and one paired screen.
        f = await flow("flow", {"handler": "lookout"})
        await flow(f"flow/{f['flow_id']}", {})
        async with s.post(f"{BASE}/api/lookout/join",
                          json={"screen_id": uuid.uuid4().hex, "name": "Test TV", "model": "Test"}) as r:
            j = await r.json()
        for _ in range(20):
            async with s.ws_connect(f"{BASE}/api/websocket") as ws:
                await ws.receive_json()
                await ws.send_json({"type": "auth", "access_token": token})
                await ws.receive_json()
                await ws.send_json({"id": 1, "type": "config_entries/flow/progress"})
                flows = [x for x in (await ws.receive_json())["result"] if x["handler"] == "lookout"]
            if flows:
                break
            await asyncio.sleep(0.2)
        await flow(f"flow/{flows[0]['flow_id']}", {})
        async with s.get(f"{BASE}/api/lookout/join/{j['request']}", headers={"X-Lookout-Join": j["secret"]}) as r:
            key = (await r.json())["key"]
        sse = Sse(s, key)
        check(await sse.open() == 200 and (await sse.next())["type"] == "hello", "Screen paired and listening")

        async def popup(within: float = 4) -> dict | None:
            try:
                while True:
                    e = await sse.next(within)
                    if e.get("type") == "popup":
                        return e
            except asyncio.TimeoutError:
                return None

        async def counter() -> int:
            return int(float((await state("counter.doorbell_person_alerts"))["state"]))

        async def timer() -> dict:
            return await state("timer.doorbell_person_pause")

        async def skip_gap() -> None:
            await service("timer", "cancel", {"entity_id": "timer.doorbell_person_pause"})
            await asyncio.sleep(0.3)

        # Button press.
        await press("ring")
        e = await popup()
        check(e is not None and e["title"] == "Doorbell" and e["pause"] is True and e["camera"] == "camera.front_door"
              and "snooze" not in e,
              f"Button press: popup 'Doorbell' that pauses playback, can't be snoozed ({e and e['title']})")
        check((await timer())["state"] == "active", "After a button press, person popups wait the gap")
        await press("person")
        check(await popup(3) is None, "Person detection straight after a button press: no popup (caption kept)")
        check(await counter() == 0, "…and it isn't counted")

        # Person detection, with the gap.
        await skip_gap()
        t0 = time.monotonic()
        await press("person")
        e = await popup()
        check(e is not None and e["title"] == "Someone at the door" and e["pause"] is False,
              f"Person: popup 'Someone at the door', no pause ({e and e['title']})")
        check(await counter() == 1, "Counted: 1")
        await press("person")
        check(await popup(3) is None, "Second person detection within the gap: no popup")

        await skip_gap()
        await press("person")
        e = await popup()
        check(e is not None and e["title"] == "Someone at the door", "After the gap: person popup again")
        check(await counter() == 2, "Counted: 2")

        # The limit: third within the window pauses person popups.
        await skip_gap()
        await press("person")
        e = await popup()
        check(e is not None and e["title"] == "Someone at the door · person alerts paused 1 min",
              f"Third within the window says it pauses ({e and e['title']})")
        t = await timer()
        check(t["state"] == "active" and t["attributes"].get("duration") == "0:01:00",
              f"Pause timer running for the pause length ({t['state']}, {t['attributes'].get('duration')})")
        await press("person")
        check(await popup(3) is None, "Person detection while paused: no popup")
        await press("ring")
        e = await popup()
        check(e is not None and e["title"] == "Doorbell", "Button press while paused: still shown")
        t = await timer()
        check(t["attributes"].get("duration") == "0:01:00", "…and the pause isn't shortened by it")

        # The window: each person popup stops counting a minute after it showed.
        wait = 66 - (time.monotonic() - t0)
        print(f"     (waiting {wait:.0f} s for the window to pass)")
        await asyncio.sleep(max(0, wait))
        c = await counter()
        check(c <= 2, f"A minute after the first person popup it no longer counts ({c})")
        await asyncio.sleep(12)
        check((await timer())["state"] == "idle", "Pause over after its minute")
        await press("person")
        e = await popup()
        check(e is not None and e["title"] == "Someone at the door", "After the pause: person popups again")

        # Back held on a person popup snoozes person popups (the screen asks Lookout).
        check(e is not None and e.get("snooze") == "1 min", f"A person popup offers a snooze ({e and e.get('snooze')})")
        async with s.post(f"{BASE}/api/lookout/snooze/{e['popup']}", headers={"X-Lookout-Key": key}) as r:
            answer = await r.json()
        t = await timer()
        check(answer.get("snoozed") == "1 min" and t["state"] == "active"
              and t["attributes"].get("duration") == "0:01:00",
              f"Holding Back snoozes: pause timer running ({answer}, {t['attributes'].get('duration')})")
        await press("person")
        check(await popup(3) is None, "…and no person popups while snoozed")
        await press("ring")
        check(await popup() is not None, "…button presses still shown")

        # Starting the pause by hand (e.g. before working outside the door).
        await service("timer", "start", {"entity_id": "timer.doorbell_person_pause", "duration": "00:30:00"})
        await press("person")
        check(await popup(3) is None, "Pause started by hand: no person popups")
        await press("ring")
        check(await popup() is not None, "…button presses still shown")
        sse.close()

    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
