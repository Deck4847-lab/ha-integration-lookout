#!/usr/bin/env bash
# Starts a fresh throwaway Home Assistant on http://127.0.0.1:8124 with Lookout and test cameras.
# Everything lives in dev/config/ (not in git) and is wiped on each start. Needs ffmpeg (with
# libx264) for the fake live camera; stop with: pkill -f "[b]in/hass -c config"
set -euo pipefail
cd "$(dirname "$0")"
rm -rf config
mkdir -p config/custom_components
cp configuration.yaml config/
ln -s ../../../custom_components/lookout config/custom_components/lookout
ln -s ../../custom_components/lookout_testcam config/custom_components/lookout_testcam
mkdir -p config/blueprints/automation
ln -s ../../../../blueprints/automation/lookout config/blueprints/automation/lookout

# The "Front door" test camera's video: a 15 fps test pattern served to one viewer at a time
# (like a camera's stream; Lookout opens one per camera). Restarts for the next viewer. Like a
# real camera it takes a while to start (2 s), and it's 800x600 so tests can tell its frames from
# the camera's 640x480 snapshots.
( while true; do
    ffmpeg -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=800x600:rate=15 \
      -vf "select=gte(t\\,2)" -c:v libx264 -preset ultrafast -tune zerolatency -g 15 -pix_fmt yuv420p \
      -f mpegts -listen 1 http://127.0.0.1:8554/live.ts </dev/null || sleep 0.2
  done ) &
SOURCE=$!
trap 'kill $SOURCE 2>/dev/null; pkill -f "[l]isten 1 http://127.0.0.1:8554" 2>/dev/null || true' EXIT

# VENV=../.venv-2611 ./run.sh tests another Home Assistant version.
"${VENV:-../.venv}/bin/hass" -c config "$@"
