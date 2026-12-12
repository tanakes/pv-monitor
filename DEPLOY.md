# Deployment — Render (free tier)

This documents what is actually deployed and how to operate it.

## What exists now

| Thing | Value |
| --- | --- |
| GitHub repo | `github.com/tanakes/pv-monitor` (public — see note below) |
| Render service | `pv-monitor` — web service, Docker, **free** plan, region **frankfurt** |
| Service URL | `https://pv-monitor-free-probe.onrender.com` |
| noVNC (login) | `https://pv-monitor-free-probe.onrender.com/vnc.html` |
| Render Key Value | `pv-state-kv` (free, frankfurt) — stores the logged-in session |
| Env vars set | `PV_HEADLESS=0`, `PV_NO_SANDBOX=1`, `PV_INTERVAL_SECONDS=900`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `PV_REDIS_URL` |

> The repo is **public** because Render cannot fetch private repos unless its
> GitHub App is connected to your account (an OAuth step that cannot be done via
> the API). The repo contains no secrets — `.env` is git-ignored.

## Why the free tier needs special handling

| Free-tier limitation | How the code handles it |
| --- | --- |
| No persistent disk | The session is stored in the Key Value instance instead (`pvmon/remote_state.py`). Only `storage_state.json` (small) is kept. |
| No Shell access | `run.py serve` opens the browser itself and watches until you log in — no shell command needed. |
| Sleeps after ~15 min idle | A background thread pings the service's own `/vnc.html` every 5 minutes. |
| No screen | Chromium runs against Xvfb; x11vnc + websockify expose it as noVNC. |

## Driving it from your phone

The bot is the remote control — no shell, no laptop needed:

| Send | What happens |
| --- | --- |
| `/login <email> <password>` | Signs in for you. **Your message is deleted immediately.** |
| `/otp 123456` | Supplies a one-time code if AWS asks for one (message deleted). |
| `/login` | Just opens the AWS sign-in browser and replies with the noVNC link. |
| `/status` | Session state, store backend, last check, slots found. |
| `/help` | The command list. |

So the whole loop from a phone is: **send `/login email password` → answer `/otp`
if asked → done.** No VNC typing, native phone keyboard, no lag.

After signing in you still need to reach the availability view once (CertMetrics →
schedule → test centre → Almaty); you can do that with a few VNC taps, but the
password part — the slow bit — is handled for you.

### What happens to your password

- The Telegram message is **deleted as soon as it is read** (both the credential
  and OTP messages).
- It is **never logged** and **never stored** — it lives only in memory for the
  duration of the sign-in attempt, then is cleared.
- It does still transit **Telegram's servers** and your own Render service. If
  that trade-off is not acceptable, use Option B (login on a computer, upload the
  session) instead — the service then never sees a password at all.

## Logging in

AWS exam scheduling is behind **AWS SSO** — Pearson VUE's own sign-in refuses
with *"you must sign in through Amazon Web Services website"*. So the login has
to go through AWS. There are two ways; the second avoids noVNC lag entirely.

### Option A — one-off login through noVNC (already running)

1. Open **`https://pv-monitor-free-probe.onrender.com/vnc_lite.html`**
   (use `vnc_lite.html`, not `vnc.html` — the lite client is far smoother).
2. The service has already opened `https://cp.certmetrics.com/amazon`, which
   redirects to the AWS sign-in page. Sign in with your AWS account.
3. Navigate to CLF-C02 → schedule at a test centre → Almaty → seat availability.
4. Leave it there. The monitor saves the session to Redis and starts polling.

### Option B — log in locally, upload the session (recommended)

No VNC at all: log in on your own machine where everything is fast, then hand the
session to Render over TLS.

1. In `pv-monitor/.env` on your PC, add the Key Value **external** URL:
   ```
   PV_REDIS_URL=rediss://red-dcedosl9el5s73adb6ug:aM1o7fLPmfnVnxksX3RlaFGh6P65IPjb@frankfurt-keyvalue.render.com:6379
   ```
2. Log in locally:
   ```powershell
   python run.py bootstrap     # Chrome opens; log in, reach availability, press Enter
   ```
3. Upload it:
   ```powershell
   python run.py upload-session
   ```
4. Within a minute Render pulls it and starts polling. You'll get the
   "monitoring active" Telegram message.

**Caveat:** the session may be tied to the IP that created it. If Render starts
reporting "session expired", the AWS-side cookies didn't transfer — fall back to
Option A.


## Findings from building this (evidence, not guesses)

Verified against the live site:

| Question | Answer |
| --- | --- |
| Does Render's IP get blocked by Akamai? | **No.** The deployed browser loaded Pearson VUE normally. |
| Does the public "Find a test center" need login? | **No.** `wsr.pearsonvue.com/testtaker/find/testcenter/AWS` returns all six Almaty centres. |
| Does it show appointment times? | **No.** It is a directory only — no Next/Continue, no availability. |
| Where do appointments come from? | The **authenticated** AWS → Pearson VUE scheduling flow. |

The six Almaty centres confirmed in Pearson VUE's catalogue (with their IDs):
BAS University `57663`, Noventiq `72076`, SynergyCom `81793`,
Kazinformtelecom `54952`, High Tech for Human `49554`.

> Pearson VUE is also advertising maintenance: Sat 12 Dec 20:00 CST – Sun 13 Dec
> 01:00 CST, during which scheduling may be unavailable.


## Watching it work

- **Telegram** — new slots, session-expiry warnings, and a one-time
  "monitoring active" confirmation.
- **Render dashboard → Logs** — the parser's view of the page. Look for
  `parsed N candidate slot(s)` and `slots: [...]`.

## The one risk I cannot remove

Render's servers use **data-centre IPs**, which Akamai (Pearson VUE's bot wall)
is suspicious of. If the logs show:

```
AKAMAI BLOCK: this host's IP is rejected by Pearson VUE
```

then the only real fix is a **residential proxy** — set `PV_PROXY_URL` in the
service's environment, e.g. `http://user:pass@host:port`, and redeploy.

## Other caveats

- **Free Key Value has persistence off** (`persistenceMode: off`). It is
  in-memory, so a Redis restart loses the session and you re-login. Fine for a
  two-week monitoring window, not for forever.
- **Cold starts** take ~30–60 s on the free plan.
- **Free tier has no disk**, so nothing else survives a restart — by design.

## Changing things

Edit `config.json` (date window, centres, interval) and push:

```powershell
git add -A
git commit -m "tune config"
git push
```

Render redeploys automatically (`autoDeployTrigger: commit`).

## Cost

Free. The service and the Key Value instance are both on Render's free plan.
