# Deployment Guide — LumiRaptors Chatbot

This guide covers deploying the bot to **Render + Neon** (free tier friendly) or **self-hosting with Docker Compose + Caddy**, plus configuring **Meta (WhatsApp & Instagram)**, **Google (Calendar & Sheets)**, and **Telegram**.

---

## 1. Database Setup (Neon Pooled PostgreSQL)

1. Create a Neon project and database.
2. Copy the **Pooled** connection string (hostname contains `-pooler`).
3. Ensure it uses the `postgresql://` (or `postgres://`) scheme — `app/db.py` automatically normalizes it for `psycopg` v3 and enables `pool_pre_ping=True` with `pool_recycle=180`.
4. Save it as `DATABASE_URL` in your host's environment variables.
   - Tables (`chat_sessions`, `processed_messages`, `sales_leads`, `bookings`, `sent_reminders`, and APScheduler's `apscheduler_jobs`) are created automatically on startup.

---

## 2. Google Cloud Setup (Calendar & Sheets)

1. In Google Cloud Console, enable:
   - **Google Calendar API**
   - **Google Sheets API**
2. Create a **Service Account**, generate a JSON key, and download it locally (never commit it).
3. **Share your Google Calendar:**
   - Open Google Calendar → Settings → target calendar → **Share with specific people or groups**.
   - Add the service account email with permission **Make changes to events**.
   - Copy the calendar's **Calendar ID** into `GOOGLE_CALENDAR_ID`.
   - **Important:** Do **not** set `GOOGLE_CALENDAR_ID=primary` — that writes to the service account's hidden private calendar instead of your calendar.
4. **Share your Google Sheet:**
   - Create a spreadsheet and share it with the service account email as **Editor**.
   - Copy the Sheet ID (from the URL `/d/<SHEET_ID>/edit`) into `GOOGLE_SHEET_ID`.
   - The `Leads` and `Bookings` tabs and headers are created automatically using `valueInputOption="RAW"`.
5. **Encode credentials for stateless hosting (Render / Docker):**
   ```powershell
   [Convert]::ToBase64String([IO.File]::ReadAllBytes("service_account.json")) | Set-Clipboard
   ```
   Paste the result into `GOOGLE_SERVICE_ACCOUNT_JSON_B64`. (On a local machine or server with a mounted key file, you may use `GOOGLE_APPLICATION_CREDENTIALS=service_account.json` instead.)

---

## 3. Meta Setup (WhatsApp Cloud API & Instagram)

### Permanent System User Token (WhatsApp)
1. Open **Meta Business Suite → Business Settings → Users → System Users**.
2. Create an **Admin** system user.
3. Assign your Meta App and WhatsApp Business Account with **Full Control**.
4. Generate a token with expiration set to **Never** and permissions:
   - `whatsapp_business_messaging`
   - `whatsapp_business_management`
5. Set `WHATSAPP_ACCESS_TOKEN` and `WHATSAPP_PHONE_NUMBER_ID`.

### Instagram Messaging API
- Set `INSTAGRAM_ACCESS_TOKEN` and `INSTAGRAM_USER_ID`.
- If using an `EAA...` Facebook/Page token, set `INSTAGRAM_GRAPH_BASE_URL=https://graph.facebook.com`.
- If using an Instagram User token (`IG...`), keep the default `INSTAGRAM_GRAPH_BASE_URL=https://graph.instagram.com`.
- Set `META_APP_SECRET` (and optionally `INSTAGRAM_APP_SECRET` if Instagram uses a separate app secret — the webhook checks both and logs **which env var name** matched, never its value).

### Webhook URLs & Subscriptions
- **Verify token:** Set `META_VERIFY_TOKEN` (must match the value entered in Meta App Dashboard).
- **WhatsApp Callback URL:** `https://<YOUR_DOMAIN>/webhook/whatsapp`
  - Subscribe to: `messages` (and optionally `smb_message_echoes` — echoes are ignored safely).
- **Instagram Callback URL:** `https://<YOUR_DOMAIN>/webhook/instagram`
  - Subscribe to: `messages` (echoes / `sender.id == INSTAGRAM_USER_ID` are ignored safely).

### Approved WhatsApp Utility Templates (outside 24-hour window)
Submit these **Utility** templates (`en`) in WhatsApp Manager. Names must match your `WA_TPL_*` env vars (5 positional body parameters: `{{1}}` Name, `{{2}}` Service, `{{3}}` Date, `{{4}}` Time, `{{5}}` Booking ID):

1. **`lumiraptors_booking_confirmed`** (`WA_TPL_BOOKING_CONFIRMED`)
   > Hi {{1}}, your LumiRaptors consultation for {{2}} is confirmed for {{3}} at {{4}} (IST). Booking ID: {{5}}. Reply here if you need to reschedule or cancel.
2. **`lumiraptors_booking_reminder`** (`WA_TPL_BOOKING_REMINDER`)
   > Reminder: Hi {{1}}, your LumiRaptors consultation for {{2}} is scheduled for {{3}} at {{4}} (IST). Booking ID: {{5}}. Reply here if you need to reschedule or cancel.
3. **`lumiraptors_booking_rescheduled`** (`WA_TPL_BOOKING_RESCHEDULED`)
   > Hi {{1}}, your LumiRaptors consultation for {{2}} (Booking ID: {{5}}) has been rescheduled to {{3}} at {{4}} (IST).
4. **`lumiraptors_booking_cancelled`** (`WA_TPL_BOOKING_CANCELLED`)
   > Hi {{1}}, your LumiRaptors consultation for {{2}} (Booking ID: {{5}}) scheduled for {{3}} at {{4}} (IST) has been cancelled.

---

## 4. Telegram Setup (Error Alerts & Team Commands)

1. Create a bot via `@BotFather` and copy the token into `TELEGRAM_BOT_TOKEN`.
2. Add the bot to your team group (or DM it), send a message, and read your chat ID from `https://api.telegram.org/bot<TOKEN>/getUpdates` → set `TELEGRAM_CHAT_ID`.
3. Generate a random secret string and set `TELEGRAM_WEBHOOK_SECRET`.
4. Register the webhook:
   ```text
   https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<YOUR_DOMAIN>/webhook/telegram&secret_token=<TELEGRAM_WEBHOOK_SECRET>
   ```
5. Telegram alerts are strictly sent for real operational errors (`llm_error`, `calendar_error`, `booking_rules_error`, `sheets_error`, `db_error`, `messaging_error`, `reminder_error`, `webhook_error`, `unhandled_error`).

---

## 5. Option A: Deploy to Render (using `render.yaml`)

1. Push this repo to GitHub (confirm `.env`, `service_account.json`, and `*.db` are **not** committed).
2. In Render Dashboard: **New → Blueprint** → select the repo. Render reads [render.yaml](render.yaml) and configures:
   - Docker build from [Dockerfile](Dockerfile)
   - Health check path `/health` (does not touch DB)
   - `PORT=10000`
3. Fill in every `sync: false` secret variable in Render Environment:
   - `META_VERIFY_TOKEN`, `META_APP_SECRET`, `INSTAGRAM_APP_SECRET`
   - `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`
   - `INSTAGRAM_ACCESS_TOKEN`, `INSTAGRAM_USER_ID` (and update `INSTAGRAM_GRAPH_BASE_URL` if using `https://graph.facebook.com`)
   - `GEMINI_API_KEY`
   - `DATABASE_URL` (Neon `-pooler` connection string)
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_WEBHOOK_SECRET`
   - `GOOGLE_SERVICE_ACCOUNT_JSON_B64`, `GOOGLE_SHEET_ID`, `GOOGLE_CALENDAR_ID`
4. Deploy and wait for `GET /health` → `200 OK {"status": "ok"}`.
5. Note: On Render's free tier, the service sleeps after ~15 minutes of inactivity. Hitting `/health` wakes it up; startup catch-up sends missed reminders only for future bookings without duplicates.

---

## 6. Option B: Self-Host with Docker Compose + Caddy

1. Copy `.env.example` to `.env` on your server and fill in all values (including `DOMAIN=bot.yourdomain.com`).
2. Point DNS `A` record for `DOMAIN` to your server's IP and open ports `80` and `443`.
3. Launch:
   ```bash
   docker compose up -d --build
   docker compose ps
   docker compose logs -f app
   ```
   Caddy ([Caddyfile](Caddyfile)) automatically provisions and renews HTTPS certificates and proxies traffic to `app:8000` ([docker-compose.yml](docker-compose.yml)).

---

## 7. Post-Deploy Verification Checklist

- [ ] `GET https://<YOUR_DOMAIN>/health` returns `200 {"status": "ok"}`.
- [ ] Meta webhook verification succeeds for `/webhook/whatsapp` and `/webhook/instagram`.
- [ ] Sending `"Hi"` on WhatsApp returns the welcome message + **All Services** list.
- [ ] Sending `"What services do you offer?"` returns plain text (never raw JSON/dict).
- [ ] Booking a consultation:
  - Service picker shows names-only + `Exit Booking`.
  - **Select Date** shows 7 upcoming open dates + `Exit Booking`.
  - Days with `> 9` open slots show **Morning / Afternoon / Evening** buttons; days with `≤ 9` show **Select Time** directly.
  - Confirming saves the event to your real Google Calendar, writes to DB & Google Sheets `Bookings` tab, and sends **one** confirmation + thank-you followed by `"Would you like help with any more services?"` + **All Services** + closing text.
- [ ] Replying `"No"` sends the short polite closing message (no welcome/fallback).
- [ ] Asking about internships/jobs does **not** create a row in the `Leads` tab.
- [ ] Asking about pricing invites consultation booking without inventing prices or sharing support phone/email.
- [ ] Reporting a dispute/refund/bug returns **both** `SUPPORT_PHONE` and `SUPPORT_EMAIL`.
- [ ] Rescheduling/cancelling with lowercase or spaced IDs (e.g., `lr - b7b8ad`) works seamlessly.
- [ ] Instagram DM echoes (`is_echo: true`) return `200 OK` without alerts or loops.
- [ ] Telegram receives alerts only on real errors; `/help` responds in the authorized chat.

---

## 8. Common Troubleshooting

| Symptom | Cause & Fix |
| --- | --- |
| WhatsApp API `401 OAuthException code: 190` | Token expired/revoked or copied with extra whitespace. Regenerate a never-expiring Admin System User token and update `WHATSAPP_ACCESS_TOKEN`. |
| Instagram send `400/404` | Verify `INSTAGRAM_USER_ID` is set and `INSTAGRAM_GRAPH_BASE_URL` matches token type (`https://graph.facebook.com` for `EAA...`). |
| Webhook `403 Invalid signature` | `META_APP_SECRET` (or `INSTAGRAM_APP_SECRET`) does not match the Meta App sending the webhook. |
| Booking succeeds in logs but missing from your Calendar | `GOOGLE_CALENDAR_ID` is probably `primary` or not shared with the service account email (**Make changes to events**). |
| `BookingRulesError: Weekly business hours (all 7 days)` | Ensure `knowledge/hours.md` lists all 7 days, including `- **Sunday:** Closed`. |
| Sheets not updating | Verify `GOOGLE_SHEET_ID` and that the service account email has **Editor** access. |
