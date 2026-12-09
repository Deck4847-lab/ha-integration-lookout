<img src="custom_components/lookout/brand/icon.png" alt="" width="96" align="right">

# Lookout

> [!WARNING]
> **This is a personal project, made for one home. It is not a general-purpose integration.**
>
> - **It does nothing on its own.** The TV side is my own Android TV launcher (Streamline), which
>   is private and not published. No app you can install speaks Lookout's protocol, so on your
>   devices it will show nothing.
> - **It has only ever been used on my setup:** one Android TV, one Android TV box, my own
>   cameras, and Home Assistant 2026.11–2026.12. Nothing else has been tried.
> - **There is no support.** Issues and requests may go unanswered. It may change or break at any
>   time without notice, and old versions won't be fixed.
>
> The code is public so I can install it with HACS, and you're welcome to read it or borrow ideas
> under the GPL. If you want camera popups on your own TV, look for a maintained integration
> instead.

A Home Assistant custom integration that shows camera popups on my TVs: the doorbell camera appears
in a corner of the screen, over whatever is on, when Home Assistant says so. The screens run my own
launcher, Streamline (not published).

- **Pairing like Bluetooth:** the screen shows a code and appears in Home Assistant under
  **Discovered**; you confirm the code. No passwords or tokens are typed on the TV.
- **Instant:** each screen keeps one HTTPS connection open to Home Assistant, which pushes popups
  down it. Screens need no open port.
- **Limited keys:** a screen's key can only receive popups and fetch the cameras it was sent (plus
  the cameras you allow it to show on request), switch those cameras' own lights, and start the
  snooze timer a popup was sent with. It can't read or control anything else.
- **On request:** a screen can show its chosen cameras whenever someone asks, e.g. with a remote
  button, flip between them with Left and Right, or show them all at once in a grid.
- **Camera lights:** a camera's own visible light (e.g. a Reolink floodlight: the light on the
  camera's device that isn't a settings-type light like a status LED) can be switched from the
  screen. A light the screen turned on goes off 5 s after the screen closes its last camera
  (flipping between cameras keeps it on). Lights switched on any other way are left alone.
- **Snooze:** a popup sent with a `snooze_timer` can start that timer from the screen (the
  doorbell blueprint uses this to pause person popups).

## Install

For my own Home Assistant. (Read the warning at the top first.)

**With HACS:** HACS → ⋮ → **Custom repositories** → add
`https://github.com/Deck4847-lab/ha-integration-lookout`, type **Integration**. Download Lookout,
restart Home Assistant, then **Settings → Devices & services → Add integration → Lookout**.

**By hand:** copy `custom_components/lookout` into your Home Assistant's
`config/custom_components/`, restart, and add it the same way.

Tested with Home Assistant 2026.11.2 and 2026.12.1.

## Pair a screen

On the TV, in the Streamline launcher: **Customise → Lookout**, enter Home Assistant's address (as
you open it in a browser). The TV shows a code. In Home Assistant, the TV appears under
**Discovered**: open it, check the code matches, and submit. The TV becomes a device with a
**Connected** sensor.

Each screen's settings (the cog on its entry):
- **Cameras to show on request**: what a remote button or tile on the screen shows. The first
  opens first; Left and Right flip through the rest in this order. Empty = off. (For Reolink, pick
  the *fluent* streams: they load faster and look fine in a popup.)
- **Popup duration**: used when an action doesn't set one.

Pairing the same screen again (e.g. after reinstalling the launcher) gives it a new key and keeps the
same device. Deleting the screen's entry cuts it off at once.

### Live pictures

A popup shows a still first, then moving pictures:

- **Cameras with a video stream** (Reolink and most IP cameras): Home Assistant's own ffmpeg reads
  the video and passes every frame on as a JPEG, at the camera's frame rate (up to 25 a second,
  scaled down to 1280 pixels wide at most). The popup starts the camera's video straight away;
  until its first frame arrives (a few seconds for some cameras), the screen gets a fresh snapshot
  twice a second. Screens showing the same camera share one
  connection to it, and it stops 10 s after the last one closes. The stream address (and the
  camera's login in it) never leaves Home Assistant.
- **Cameras without one**, or when the video won't start: a fresh snapshot twice a second, as
  Home Assistant's own camera preview does. Video that won't start is tried again after 5 s, then
  10, 20… up to every 5 minutes, and an open popup switches back to live video as soon as it works
  (also after a camera drops its video mid-popup). The log says why (logins removed; at most one
  warning an hour per camera, the rest in the debug log).

For a smoother picture, raise the frame rate of the camera's sub-stream (for Reolink, the
*fluent* stream) in the camera's own settings. Each frame is decoded and re-encoded while a popup is
open: light work for a small sub-stream, heavier for a camera's full-resolution stream.

## Actions

### `lookout.show_camera`

| Field | |
|---|---|
| `camera` | Camera entity to show (required) |
| `screens` | Lookout devices; empty = every screen |
| `title` | Caption; empty = the camera's name |
| `seconds` | 5–600; empty = each screen's setting |
| `pause` | Pause what's playing on the screen (apps, not HDMI) |
| `snooze_timer` | A timer helper the screen may start from this popup (Streamline: Back held) |
| `snooze_minutes` | 1–1440: how long it runs; empty = the timer's own duration |

Returns which screens showed it and which were offline:

```yaml
action: lookout.show_camera
data:
  camera: camera.reolink_doorbell_fluent
  title: Doorbell
  pause: true
```

### `lookout.close_popup`

`screens` (optional). Closes the popup.

## Doorbell blueprint

[`blueprints/automation/lookout/doorbell_popups.yaml`](blueprints/automation/lookout/doorbell_popups.yaml):
the doorbell camera on screens when someone presses the button, or when the doorbell's person
detection sees someone (for people who knock).

- **Button presses always show**, captioned "Doorbell", and can pause what's playing.
- **Person detection** ("Someone at the door") never pauses anything, shows at most once every
  2 minutes, and after 5 within 15 minutes pauses itself for 2 hours (the 5th popup says so).
  All of these numbers are in the form.
- Person popups also wait 2 minutes after a button press, so its caption stays.
- The pause is a timer helper: start it yourself before working outside the door, or hold Back on
  a person popup (Streamline 3.17); cancel it to resume early. Button presses still show.

Import: **Settings → Automations & scenes → Blueprints → Import blueprint**, with
`https://github.com/Deck4847-lab/ha-integration-lookout/blob/main/blueprints/automation/lookout/doorbell_popups.yaml`.
It needs a **Counter** helper and a **Timer** helper (duration 02:00:00, Restore on).

## How screens talk to it

All under `/api/lookout`, through the same address as the Home Assistant UI (reverse proxies work;
event streams send `X-Accel-Buffering: no`).

| Request | |
|---|---|
| `POST /join` `{"screen_id", "name", "model"}` | Starts pairing. Returns `request`, `secret`, `code`, `expires` (s). Rate-limited per address. |
| `GET /join/{request}` + `X-Lookout-Join: <secret>` | `pending`, then once confirmed `{"status": "approved", "key"}` (collectable once); `404` if unknown or expired |
| `GET /events` + `X-Lookout-Key` | Server-sent events, one JSON object per `data:` line: `hello` (`name`, `cameras` = `[{id, name, light}]` in order, `seconds`), `popup` (`popup`, `camera`, `title`, `seconds`, `pause`, `light`, and `snooze` = e.g. `"2 h"` if it can be snoozed), `close`, `bye` (reconnect). `: ping` comments every 20 s. |
| `GET /camera/{entity_id}` + key | One picture |
| `GET /camera/{entity_id}/stream` + key | Multipart JPEG, each part with `Content-Length`: live video frames, or snapshots about twice a second (see Live pictures). `?max_fps=N` (1–30): fewer live frames, e.g. for a grid |
| `POST /camera/{entity_id}/light` + key | Switches the camera's light; `{"on": true/false}`. `404` = no light |
| `POST /snooze/{popup}` + key | Starts the popup's snooze timer; `{"snoozed": "2 h"}`. `404` = that popup can't be snoozed |

`401` = the key is unknown (screen removed or re-paired: pair again). `403` = not a camera this
screen was sent. `429` = too many wrong keys or pairing requests from that address; wait.

## Development

`dev/run.sh` starts a throwaway Home Assistant on `http://127.0.0.1:8124` with Lookout and three fake
cameras (state in `dev/config/`, wiped each start): one with live video (a 15 fps test pattern from
ffmpeg, which must be installed; its device also has a floodlight and a status LED), one with
stills only, one whose video never starts. `dev/smoke_test.py` then plays a TV against it:
pairing, popups, pictures, lights, settings, re-pairing, removal and the limits. `dev/blueprint_test.py`
drives the doorbell blueprint with a fake doorbell (short times: about 2 minutes).

```
python3.14 -m venv .venv && .venv/bin/pip install homeassistant==2026.12.1
./dev/run.sh &
.venv/bin/python dev/smoke_test.py
```

## Licence

Copyright © 2026 Deck4847

Lookout is free software: you can redistribute it and/or modify it under the terms of the
[GNU General Public License version 3](LICENSE) or (at your option) any later version. It comes
with no warranty. Changed versions you share must be under the same licence, with their source.
