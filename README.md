# Pearson VUE seat monitor — CLF-C02 (Almaty)

Watches the six Almaty Pearson VUE test centres for any AWS Certified Cloud
Practitioner (**CLF-C02**) appointment between **2026-12-12 and 2026-12-26** and
pushes a Telegram message for every new slot it finds (date, time, centre name,
address).

---

## Why not just cookies?

Short answer: **cookies alone will not work. Use a real browser.**

The site you linked (`wsr.pearsonvue.com`) is behind **Akamai Bot Manager**. The
`agw-cookie-afn` cookie in your list is Akamai's; the `__ssds` / `__uzm*` ones are
Pearson VUE's own session/consent cookies. Two things make copying them useless:

1. **Akamai validates a live browser fingerprint**, not just the cookies. It needs
   its sensor payload and a matching TLS/JA3 fingerprint. Copy a cookie jar into
   `requests`/`curl` and you get bounced. I verified this — a plain fetch of your
   URL returns:

   > *"Unfortunately, your browser does not meet our security requirements…"*

2. **The cookies are short-lived and session-bound.** `agw-cookie-afn` expires
   with the session, so a copied jar goes stale within minutes/hours anyway.

The reliable approach is a **persistent real browser** (Playwright): you log in
once, the profile keeps the Akamai/session state alive, and every check is a real
page load. That is what this tool does.

> There is no public Pearson VUE availability API. Browser automation is the
> pragmatic route.

---

## Setup

Requires Python 3.10+.

```powershell
cd pv-monitor
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
```

`channel="chrome"` is used when a real Chrome is installed (it is less likely to
trip Akamai than bundled Chromium); otherwise it falls back automatically.

### Telegram

```powershell
Copy-Item .env.example .env
# edit .env: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
python run.py test-telegram
```

Get the token from [@BotFather](https://t.me/BotFather); get the chat id by
messaging your bot and reading
`https://api.telegram.org/bot<TOKEN>/getUpdates`.

---

## Use

Run these from the `pv-monitor` folder, in order.

```powershell
# 1. Log in ONCE in a visible browser and reach the seat-availability page.
python run.py bootstrap

# 2. One check; dumps every JSON payload + the DOM to debug/<timestamp>/.
python run.py dump

# 3. One check + notify on new slots (good for a manual test).
python run.py once

# 4. Continuous monitoring.
python run.py watch
```

**What `bootstrap` does:** opens Chrome at Pearson VUE, waits while *you* log in
and navigate to the CLF-C02 seat-availability page for Almaty (proximity search →
pick a centre → Show appointments), then press Enter. It saves the page URL to
`state/session.json` and keeps the logged-in profile in `profile/`.

**What `watch` does:** every `interval_seconds` (± jitter) it re-opens that page,
reads availability, filters to your date window, and Telegrams anything new.
Before it can find slots, run `dump` once and check `debug/…/network/*.json`.

---

## Configuration (`config.json`)

| Key | Meaning |
| --- | --- |
| `exam.code` / `exam.label` | Shown in notifications. |
| `date_window.from` / `.to` | Only slots inside this window trigger alerts. |
| `test_centers` | The six Almaty centres (used to label each slot). |
| `monitor.interval_seconds` | Poll interval (default 900 = 15 min). |
| `monitor.jitter_seconds` | Random ± applied to each interval. |
| `monitor.headless` | `false` = visible window (more reliable against bot checks). |
| `selectors.*` | Optional CSS selectors for the DOM fallback parser. |
| `replay_steps` | Optional UI steps to re-drive the flow if the URL goes stale. |

Secrets stay in `.env` (git-ignored). `state/`, `debug/` and `profile/` are also
git-ignored.

### If it finds nothing

That is expected until the parser is tuned to the live DOM. Run `python run.py dump`
and look at:

- `debug/<stamp>/network/*.json` — the real availability payload (the good stuff),
- `debug/<stamp>/page.html` and `page.png` — the rendered page.

The payload structure tells you which selectors/field names to pin down. Share the
dump and the parser gets locked in exactly.

---

## Running it continuously on Windows

Use Task Scheduler to run `watch` at logon (visible browser needs a desktop
session):

```powershell
$action  = New-ScheduledTaskAction -Execute "python" `
  -Argument "run.py watch" -WorkingDirectory "C:\path\to\pv-monitor"
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "PV-CLF-C02-Monitor" -Action $action -Trigger $trigger
```

Or just leave `python run.py watch` in a terminal.

---

## Notes / limits

- **A rolling booking window.** Pearson VUE only shows availability a few months
  ahead, so far-future dates may simply not be offered yet. The tool reports what
  the site exposes.
- **`conversationId` expires.** The deep link from your message is per-session;
  that's why `bootstrap` re-saves a fresh resume URL.
- **Anti-bot.** Aggressive polling gets you rate-limited or challenged. 15 min is
  a sane interval; don't drop below ~5 min.
- **Terms of service.** Pearson VUE's terms discourage automated access. This is
  your own account and your own exam; keep the interval polite and use it for
  personal monitoring.

## Layout

```
pv-monitor/
  run.py                 # CLI: bootstrap | dump | once | watch | test-telegram
  config.json            # centres, window, interval, selectors
  .env                   # Telegram secrets (git-ignored)
  pvmon/
    config.py            # config + .env loading
    browser.py           # persistent Playwright context
    availability.py      # JSON/DOM extraction -> Slot objects
    notifier.py          # Telegram Bot API
    state.py             # JSON persistence + anti-spam store
  profile/  state/  debug/  logs/   # created at runtime
```
