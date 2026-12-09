#!/usr/bin/env bash
# Starts a fresh throwaway Home Assistant on http://127.0.0.1:8124 with Lookout and two test
# cameras. Everything lives in dev/config/ (not in git) and is wiped on each start.
set -euo pipefail
cd "$(dirname "$0")"
rm -rf config
mkdir -p config/custom_components
cp configuration.yaml config/
ln -s ../../../custom_components/lookout config/custom_components/lookout
ln -s ../../custom_components/lookout_testcam config/custom_components/lookout_testcam
mkdir -p config/blueprints/automation
ln -s ../../../../blueprints/automation/lookout config/blueprints/automation/lookout
# VENV=../.venv-2611 ./run.sh tests another Home Assistant version.
exec "${VENV:-../.venv}/bin/hass" -c config "$@"
