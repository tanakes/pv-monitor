# Pearson VUE CLF-C02 monitor - container image for Render.
#
# Why this is more than "pip install and run":
#   * Chrome must render somewhere -> Xvfb provides a virtual display.
#   * You must be able to log in by hand -> x11vnc + noVNC expose that display
#     over the web, so the login happens from your normal browser.
#   * Playwright needs the Chromium system libraries -> --with-deps pulls them in.

FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

# Virtual display + VNC + noVNC web client.
# libatomic1 is required by Playwright's bundled Node driver.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      xvfb x11vnc novnc websockify ca-certificates procps libatomic1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install -r requirements.txt \
 && python -m playwright install --with-deps chromium

COPY . .

# Headful Chromium against the virtual display; no sandbox inside a container.
ENV DISPLAY=:99 \
    PV_HEADLESS=0 \
    PV_NO_SANDBOX=1 \
    SCREEN=1440x900x24

EXPOSE 8080
CMD ["bash", "docker/entrypoint.sh"]
