#!/usr/bin/env bash
# Boot sequence for the Render service:
#   Xvfb  -> virtual display :99
#   x11vnc-> VNC server on that display
#   websockify --web -> serves noVNC on $PORT (Render's HTTP port) and proxies VNC
#   run.py watch -> the actual monitor, in the background of this shell
set -euo pipefail

export DISPLAY="${DISPLAY:-:99}"
SCREEN="${SCREEN:-1440x900x24}"
PORT="${PORT:-8080}"
VNC_PORT="${VNC_PORT:-5900}"

echo "[entrypoint] starting Xvfb on ${DISPLAY} (${SCREEN})"
Xvfb "${DISPLAY}" -screen 0 "${SCREEN}" -nolisten tcp -nolisten unix &
sleep 1

echo "[entrypoint] starting x11vnc on port ${VNC_PORT}"
x11vnc -display "${DISPLAY}" -forever -shared -nopw -noxdamage \
       -rfbport "${VNC_PORT}" -quiet &
sleep 1

echo "[entrypoint] serving noVNC on 0.0.0.0:${PORT}"
echo "[entrypoint] -> log in here:  https://<your-service>.onrender.com/vnc.html"
websockify --web /usr/share/novnc "0.0.0.0:${PORT}" "localhost:${VNC_PORT}" &
sleep 1

echo "[entrypoint] starting monitor (idles until a session exists)"
python run.py watch &

# Keep the container alive and forward signals to the web server.
wait -n
