# 🎮 Epic Games Auto-Claimer

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-blue?style=flat-square&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Automation-Playwright-green?style=flat-square&logo=playwright&logoColor=white" alt="Playwright" />
  <img src="https://img.shields.io/badge/Cloud-GitHub_Actions_%7C_Docker_%7C_Render-2088FF?style=flat-square&logo=githubactions&logoColor=white" alt="Cloud Hosting" />
  <img src="https://img.shields.io/badge/Notifications-Discord_Webhook-5865F2?style=flat-square&logo=discord&logoColor=white" alt="Discord" />
  <img src="https://img.shields.io/badge/Interface-Modern%20Dark%20GUI-blueviolet?style=flat-square" alt="GUI" />
</p>

**Never miss a free Epic Games title again — locally via Desktop GUI, or hands-free in GitHub Actions, Docker, or Render.**

---

## ⚡ Features & Recent Reliability Improvements

- ☁️ **GitHub Actions (Free, Zero Server)**: Runs automatically on schedule using **Xvfb virtual display** (`HEADLESS_MODE=false`) so Linux server Chromium behaves like a real visible browser during checkout.
- 🐳 **Docker & Built-in `--daemon` Scheduler**: Run 24/7 on any VPS/server (`docker compose up -d`) with configurable `SCHEDULE_DAYS` (`thu,fri` or `daily` for December Holiday Mystery Games).
- 🧭 **Render Blueprint Ready**: Includes `render.yaml` for Render Docker Cron Jobs.
- 🛡️ **Checkout & Interstitial Hardening**: Automatically handles cookie banners, mature-content age gates, EULA prompts, `"Loading"` button transitions, serialized checkout modals, and verifies a free (`$0.00` / `Free`) total before placing any order.
- 🔔 **Discord Alerts**: Sends rich embeds for claimed games and operational alerts if a session expires or hits a login CAPTCHA.
- 📂 **Lite Mode / Google Sheets**: Logs to Google Sheets when credentials are provided, or automatically falls back to `claimed_games_lite.csv`.

---

## 🔑 Environment Variables & Secrets Reference

Copy `.env example` to `.env` locally, or add these keys in **GitHub Secrets** / **Render Env Vars**:

| Key | Required? | Description |
| :--- | :---: | :--- |
| `EPIC_EMAIL` | **Yes** | Your Epic Games account email |
| `EPIC_PASSWORD` | **Yes** | Your Epic Games account password |
| `EPIC_TOTP_SECRET` | Recommended | 2FA Authenticator App manual entry key (spaces are stripped automatically) |
| `EPIC_SESSION_BASE64` | Recommended (Cloud) | Base64-encoded `epic_session.json` from running `python auth.py` locally — avoids fresh-login CAPTCHAs on cloud IPs |
| `DISCORD_WEBHOOK_URL` | Optional | Discord Webhook URL for claim & alert notifications |
| `GOOGLE_CREDENTIALS_BASE64` | Optional | Base64-encoded `credentials.json` for Google Sheets sync (omit for Lite CSV mode) |
| `GOOGLE_SHEET_NAME` | Optional | Google Sheet name (defaults to `EpicGamesLog`) |
| `HEADLESS_MODE` | Optional | `true` or `false` (use `false` under `xvfb-run` in CI/Docker for reliable checkout) |
| `MAX_CONCURRENT_GAMES` | Optional | Concurrent page tabs (default `2`; checkout modal itself is serialized) |
| `BROWSER_CHANNEL` | Optional | `brave` or `chrome` locally (auto-prefers Brave locally if installed), `chromium` on Linux servers / CI / Docker |
| `BROWSER_EXECUTABLE_PATH` | Optional | Explicit path to `brave.exe` / Chrome binary (overrides `BROWSER_CHANNEL`) |
| `SCHEDULE_DAYS` | Optional (`--daemon`) | `thu,fri` (default), `fri`, or `daily` (December holiday drops) |
| `SCHEDULE_TIME_UTC` | Optional (`--daemon`) | UTC run time in `HH:MM` (default `16:30`, i.e., 10:00 PM IST) |

### Generate Base64 Secrets (PowerShell)
```powershell
# Option A: Log in via auth.py
python auth.py

# Option B (Recommended if already logged in on Brave):
# In Brave on https://store.epicgames.com, click Export -> JSON (e.g. via Cookie-Editor), then run:
python auth.py --import-clipboard
# (Or save the exported file as cookies.json and run: python auth.py --import-cookies cookies.json)

# Copy EPIC_SESSION_BASE64 to clipboard:
[Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path "epic_session.json").Path)) | Set-Clipboard

# Copy GOOGLE_CREDENTIALS_BASE64 to clipboard (if using Google Sheets):
[Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path "credentials.json").Path)) | Set-Clipboard
```

---

## ☁️ Hosting Options

### Option 1: GitHub Actions (Recommended — 100% Free)
1. Push this repo to a **private** GitHub repository.
2. Go to **Settings > Secrets and variables > Actions** and add `EPIC_EMAIL`, `EPIC_PASSWORD`, `EPIC_TOTP_SECRET`, `EPIC_SESSION_BASE64`, and optionally `DISCORD_WEBHOOK_URL` / `GOOGLE_CREDENTIALS_BASE64`.
3. [claim_games.yml](.github/workflows/claim_games.yml) runs automatically every **Thursday & Friday at 16:30 UTC (10:00 PM IST)** inside `xvfb-run` virtual display.
4. For **December daily free games**, uncomment `- cron: '30 16 * * *'` in [claim_games.yml](.github/workflows/claim_games.yml).

### Option 2: Docker / Self-Hosted Server
```bash
# 1. Create .env from template
copy ".env example" .env

# 2. Start daemon (runs on SCHEDULE_DAYS / SCHEDULE_TIME_UTC with Xvfb)
docker compose up -d --build
```
Change `SCHEDULE_DAYS=daily` in `.env` during December Holiday Mystery Games and restart with `docker compose up -d`.

### Option 3: Render Cron Job
1. Connect your repository in Render using [render.yaml](render.yaml) (a paid `type: cron` Docker service; note Render Cron Jobs have no persistent disk, so `EPIC_SESSION_BASE64` is required).
2. Fill in the `sync: false` secrets in the Render Dashboard.
3. Update `schedule` in `render.yaml` (`"30 16 * * 4,5"`, `"30 16 * * 5"`, or `"30 16 * * *"` in December).

---

## 🖥️ Local Desktop Setup (Python / GUI)

```powershell
# (Recommended) Create and activate an isolated virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
python -m playwright install chromium

# First-time manual login (saves epic_session.json + epic_browser_data/)
python auth.py

# Launch Dark Mode GUI
python gui.py

# Or run one-off / scheduled CLI
python bot.py
python bot.py --daemon
```

---

## ⚠️ Note on CAPTCHAs
If an Epic session expires on a new IP and triggers an Arkose/hCaptcha puzzle, automated scripts cannot bypass it. The bot will detect the challenge, save a screenshot, send a Discord alert (if configured), and stop cleanly so you can refresh `epic_session.json` locally via `python auth.py` and update `EPIC_SESSION_BASE64`.

---

**Made with 🩵 by [Amit Kumar Garai](https://amitcodes.in/).**
