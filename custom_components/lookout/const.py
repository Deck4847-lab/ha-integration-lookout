"""Constants for Lookout."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "lookout"

# Config entries: one "hub" entry (makes Lookout's web endpoints exist, so screens can pair),
# then one entry per paired screen.
CONF_KIND: Final = "kind"
KIND_HUB: Final = "hub"
KIND_SCREEN: Final = "screen"
HUB_UNIQUE_ID: Final = "lookout_hub"

CONF_SCREEN_ID: Final = "screen_id"
CONF_MODEL: Final = "model"
CONF_KEY_HASH: Final = "key_hash"

# Screen options
CONF_CAMERAS: Final = "cameras"  # cameras the screen may show on request, in flip-through order
CONF_SECONDS: Final = "seconds"  # popup duration when an action doesn't say
DEFAULT_SECONDS: Final = 30

# Service fields
ATTR_CAMERA: Final = "camera"
ATTR_SCREENS: Final = "screens"
ATTR_TITLE: Final = "title"
ATTR_SECONDS: Final = "seconds"
ATTR_PAUSE: Final = "pause"

SERVICE_SHOW_CAMERA: Final = "show_camera"
SERVICE_CLOSE_POPUP: Final = "close_popup"

# Web API (all under /api/lookout; screens authenticate with their own key, never a HA token)
URL_JOIN: Final = "/api/lookout/join"
URL_JOIN_STATUS: Final = "/api/lookout/join/{request_id}"
URL_EVENTS: Final = "/api/lookout/events"
URL_CAMERA: Final = "/api/lookout/camera/{entity_id}"
URL_CAMERA_STREAM: Final = "/api/lookout/camera/{entity_id}/stream"
HEADER_KEY: Final = "X-Lookout-Key"
HEADER_JOIN: Final = "X-Lookout-Join"

# Pairing
JOIN_TTL: Final = 600  # seconds a pairing request stays open
MAX_PENDING_JOINS: Final = 5
JOINS_PER_IP: Final = 5  # per JOIN_WINDOW
JOIN_WINDOW: Final = 600

# Failed keys: after this many from one address within the window, that address waits.
MAX_AUTH_FAILURES: Final = 10
AUTH_WINDOW: Final = 600

# Connections and pictures
HEARTBEAT: Final = 20  # seconds between keep-alive comments on the event stream
FRAME_INTERVAL: Final = 0.5  # camera stream: at most 2 pictures a second (like HA's own proxy)
STREAM_MAX: Final = 600  # a single camera stream never runs longer than this
FULL_SCREEN_MAX: Final = 300  # the screen may keep a popup full screen this long
VIEW_MARGIN: Final = 60  # extra time a screen may keep fetching a camera it was sent

SIGNAL_CONNECTED: Final = "lookout_connected_{}"
