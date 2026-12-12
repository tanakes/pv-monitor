# Deploying to Render (24/7)

Render *can* host this, but it needs a browser it can show you, a disk that
survives restarts, and — ideally — a residential proxy. This file walks through
all three.

**Cost:** a paid instance (~$7/mo, Starter) **plus** a 1 GB persistent disk
(~$0.25/mo). The free tier spins down after inactivity and cannot mount a disk,
so it will not work.

**Residual risk:** Render's servers use data-centre IPs, which Akamai (Pearson
VUE's bot wall) is suspicious of. A **residential proxy** is the mitigation and
is strongly recommended. Without one, expect intermittent challenge pages.

> Note: your monitoring window is 2026-12-12 → 2026-12-26 — about two weeks. If
> your PC can stay on, running it locally is free and dodges the IP problem
> entirely. Render is the choice when that is not possible.

---

## 1. Push the code to a repo

Render deploys from Git. Create a **private** GitHub repo and push the
`pv-monitor` folder:

```powershell
cd pv-monitor
git init
git add .
git commit -m "Pearson VUE CLF-C02 monitor"
git branch -M main
git remote add origin https://github.com/<you>/pv-monitor.git
git push -u origin main
```

`.env`, `profile/`, `state/` and `debug/` are git-ignored — no secrets get pushed.

## 2. Create the service

1. Render dashboard → **New** → **Blueprint**.
2. Pick the repo. Render reads `render.yaml`.
3. Click **Apply**. First build takes a few minutes (Chromium download).

## 3. Set the secrets

In the service → **Environment**, fill in the `sync: false` values:

| Key | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | from @BotFather |
| `TELEGRAM_CHAT_ID` | from `getUpdates` (see README) |
| `PV_PROXY_URL` | *optional but recommended*, e.g. `http://user:pass@host:port` |

Save → Render redeploys.

## 4. Log in through noVNC

Your service URL looks like `https://pv-monitor-xxxx.onrender.com`. Open:

```
https://pv-monitor-xxxx.onrender.com/vnc.html
```

You now see the virtual display. Log in to Pearson VUE **inside that page**:

1. Render dashboard → your service → **Shell** tab.
2. Run:
   ```bash
   python run.py bootstrap
   ```
3. A Chrome window appears in the noVNC page. Log in, navigate to the CLF-C02
   seat-availability page for Almaty, then press Enter back in the Shell.

That writes `state/session.json` on the persistent disk, and the already-running
`watch` loop picks it up within a minute.

## 5. Confirm it works

In the Shell:

```bash
python run.py test-telegram   # you should get a message
python run.py once            # one real check
python run.py dump            # saves payloads to /data/debug/<stamp>/
```

`dump` is the important one: it captures the real availability JSON. `cat` it
from the Shell, or download via the noVNC/disk, and the parser can be pinned to
exact field names.

## 6. When the session expires

You'll get a Telegram message. Open `vnc.html`, run `python run.py bootstrap`
again, log in, press Enter. The disk keeps everything else. The monitor idles in
the meantime and does not hold the browser profile lock, so the re-login always
works.

---

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `vnc.html` → connection refused | Websockify not up. Check service logs; the health check path is `/vnc.html`. |
| Page shows "browser does not meet security requirements" | Akamai flagged the data-centre IP. Add `PV_PROXY_URL` (residential). |
| Deploy fails: "disk not allowed" | Instance plan is free. Switch to Starter+. |
| `Target page, context closed` at login | Two processes used the same profile. `watch` idles when `NEEDS_LOGIN` is set, so just re-run `bootstrap`. |
| Login page loops | Widen the VNC window; Pearson VUE's layout needs ~1366x900. |
| No Telegram messages | Re-run `python run.py test-telegram` and read the error. |
