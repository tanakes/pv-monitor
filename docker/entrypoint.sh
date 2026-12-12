#!/usr/bin/env bash
# Boot sequence for the Render service:
#   Xvfb       -> virtual display :99
#   x11vnc     -> VNC server on that display
#   websockify -> serves noVNC on $PORT (Render's HTTP port) and proxies VNC
#   run.py serve -> the monitor: waits for login if needed, then polls
set -euo pipefail

export DISPLAY="${DISPLAY:-:99}"
SCREEN="${SCREEN:-1440x900x24}"
PORT="${PORT:-8080}"
VNC_PORT="${VNC_PORT:-5900}"

echo "[entrypoint] starting Xvfb on ${DISPLAY} (${SCREEN})"
Xvfb "${DISPLAY}" -screen 0 "${SCREEN}" -nolisten tcp -nolisten unix &
sleep 1

echo "[entrypoint] starting x11vnc on port ${VNC_PORT}"
x11vnc -display "${DISPLAY}" -forever -shared -nopw -noxdamage -threads \
       -rfbport "${VNC_PORT}" -quiet &
sleep 1

echo "[entrypoint] serving noVNC on 0.0.0.0:${PORT}"
echo "[entrypoint] -> open  https://<service>.onrender.com/vnc.html  to log in"
websockify --web /usr/share/novnc "0.0.0.0:${PORT}" "localhost:${VNC_PORT}" &
sleep 1

echo "[entrypoint] starting monitor (serve mode)"
python run.py serve &

# Keep the container alive and forward signals to the web server.
wait -n
