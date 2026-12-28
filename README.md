# LumiRaptors WhatsApp & Instagram Chatbot

Production FastAPI + LangGraph chatbot for **LumiRaptors** (https://lumiraptors.com) operating on **WhatsApp Cloud API** and **Instagram Messaging API** (`v27.0`).

---

## Features

- **Dual-platform parity (WhatsApp & Instagram)** with native platform UI:
  - **WhatsApp:** Interactive List menus (`All Services`, names-only service picker, `Select Date`, `Select Time`), Reply Buttons (`Morning` / `Afternoon` / `Evening`, `Exit`), and clean follow-up messages.
  - **Instagram:** Equivalent numbered lists and native `Exit` quick replies.
- **Knowledge-grounded English & Hinglish Q&A** (`knowledge/*.md`):
  - Swappable LangChain chat model (`LLM_PROVIDER=google_genai`, `LLM_MODEL=gemini-3.5-flash-lite` by default).
  - Strict `StructuredBotReply` JSON output + 4-stage fallback parser (`json.loads` → `ast.literal_eval` → regex → hard outbound guardrail) so raw dicts/JSON are never sent to customers.
  - Dynamic **IST (`Asia/Kolkata`) offer expiry filtering** based on `Valid Until:` timestamps in `knowledge/offers.md`.
  - No fabricated pricing, offers, timelines, or business hours (there is no `pricing.md`).
- **Routing policy:**
  - **Work, pricing, collaboration, contact, and general inquiries** → invite to book a consultation call (no custom price guesses; support phone/email stripped if leaked).
  - **Disputes, urgent issues, bugs, complaints, and refund/billing issues** → share both customer support phone (`SUPPORT_PHONE`) and email (`SUPPORT_EMAIL`).
  - **Declining (`No`, `Not now`, `Nope`, `nahi`, etc.)** → short polite closing reply in the user's language (no duplicate welcome, no stray fallback).
  - **Off-topic / abuse / prompt injection** → deterministic guardrails and secret scrubbing.
- **Google Calendar consultation booking (`app/booking_service.py`, `app/booking_flow.py`):**
  - Book, view/status check, reschedule, and cancel **only the customer's own bookings** (ownership enforced via `extendedProperties.private`).
  - Rules parsed strictly from `knowledge/hours.md` (timezone, all 7 days, minimum notice, slot length, buffer, optional holidays).
  - Global `LR-XXXXXX` Booking ID parser (`extract_booking_id` / `normalize_booking_id`) tolerates lowercase and optional spaces around the hyphen; accepts bare IDs during pending prompts.
  - **Date selection:** Rolling list of **7 available open dates** (skips closed days, holidays, and fully booked days).
  - **Time selection:** Clean message body (no plain-text slot dumps). If `≤ 9` open slots exist, shows **Select Time** directly; if `> 9`, uses a two-step **Morning / Afternoon / Evening** → **Select Time** flow (with **Back** and **Exit Booking**) respecting Meta's 10-row list / 3-button limits.
  - **Double-booking prevention:** Checks both Google Calendar and DB bookings under an async lock with 15-minute buffer validation.
  - **Single confirmation + follow-up:** Sends **one** confirmation/thank-you message after saving to Google Calendar, followed by `"Would you like help with any more services?"` + **All Services** list + closing text.
- **Database & Google Sheets persistence (`app/db.py`, `app/models.py`, `app/persistence.py`, `app/sheets_client.py`):**
  - SQLAlchemy (`sqlite:///bot.db` locally, Neon pooled PostgreSQL with `pool_pre_ping=True` in production).
  - Persists sales leads (`Leads` tab) and bookings (`Bookings` tab) with `valueInputOption="RAW"` (formula-injection safe). Intern/job/careers queries are excluded from sales leads.
- **Confirmations & restart-safe reminders (`app/reminders.py`):**
  - APScheduler 3.x with persistent `SQLAlchemyJobStore` and `sent_reminders` idempotency ledger.
  - Startup catch-up sends missed reminders **only for future appointments**, never twice.
  - Uses approved **WhatsApp Utility templates** outside the 24-hour customer service window.
  - Instagram customers receive WhatsApp messages **only after explicit consent** and a validated phone number.
- **Security & reliability:**
  - `GET` webhook token check (`META_VERIFY_TOKEN`) and `POST` HMAC `X-Hub-Signature-256` verification (`META_APP_SECRET`; Instagram also tries `INSTAGRAM_APP_SECRET` and logs which secret matched, never its value).
  - Fast `200 OK` webhook ACK, persistent idempotent deduplication, and per-chat FIFO processing queue.
  - Echo messages dropped cleanly (`is_echo`, `is_self`, `sender.id == INSTAGRAM_USER_ID`).
  - Telegram alerts reserved strictly for real operational errors (`llm_error`, `calendar_error`, `booking_rules_error`, `sheets_error`, `db_error`, `messaging_error`, `reminder_error`, `webhook_error`, `unhandled_error`).
  - `/health` never touches the database.

---

## Project Layout

```text
app/
  main.py              FastAPI entrypoint, lifespan, routes, Telegram error filter
  config.py            Pydantic Settings loaded from env
  webhooks.py          HMAC signature verification & WA/IG payload parsers
  dispatcher.py        Idempotent deduplicator & per-chat FIFO queue
  handlers.py          Event handler, welcome & follow-up menus, outbound sends
  messaging.py         WhatsApp Cloud API & Instagram Messaging API clients
  echo_tracker.py      Outbound message ID tracker
  graph.py             LangGraph workflow, structured JSON parser & routing policy
  llm.py               Swappable LangChain model builder + StructuredBotReply schema
  knowledge.py         knowledge/*.md loader & IST offer expiry filter
  guardrails.py        Language detection, menus, decline/abuse/injection/raw-dict guards
  booking_rules.py     hours.md parser, validators, Booking ID normalizer
  booking_service.py   Google Calendar booking/view/reschedule/cancel with locking
  booking_flow.py      Multi-turn booking, 7-day rollover, two-step period->slot UX
  calendar_client.py   Google Calendar API v3 client
  sheets_client.py     Google Sheets API v4 client (RAW input)
  google_auth.py       Service account loader (file path or base64 JSON)
  db.py                SQLAlchemy engine/session setup (SQLite & pooled Postgres)
  models.py            ORM tables (sessions, dedup, leads, bookings, sent_reminders)
  persistence.py       DB + Sheets upsert service
  state_store.py       Per-chat state, history & alert hooks
  reminders.py         APScheduler persistent reminders & catch-up
  telegram_client.py   Telegram Bot API client
  telegram_commands.py Authorized team command handler (/help, /paused, /pause, /resume)
knowledge/
  faq.md               Company overview, contact info, open Careers role
  hours.md             Business hours (IST) & booking rules (all 7 days required)
  offers.md            Time-limited offers with IST "Valid Until:" timestamps
  services.md          Core Services & Consulting catalog
tests/
  test_webhooks.py     Webhook verification, signatures, dedup, FIFO, /health
  test_knowledge.py    IST expiry, LLM schema, fallback parser, guardrails
  test_booking.py      Rules, Calendar locking, ownership, 7-day & period->slot flows, decline
  test_persistence.py  DB models, pooled Postgres config, Sheets RAW sync, careers filter
  test_handover.py     Routing policy, echoes, Telegram commands & error-only alerts
  test_reminders.py    24h window, templates, IG consent gate, APScheduler, catch-up
```

---

## HTTP Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness check (`{"status": "ok"}`). Never touches the DB. |
| `GET` | `/webhook/whatsapp` | Meta webhook verification challenge |
| `POST` | `/webhook/whatsapp` | Inbound WhatsApp Cloud API events (HMAC verified) |
| `GET` | `/webhook/instagram` | Meta webhook verification challenge |
| `POST` | `/webhook/instagram` | Inbound Instagram Messaging events (HMAC verified) |
| `POST` | `/webhook/telegram` | Team command webhook (`X-Telegram-Bot-Api-Secret-Token` optional) |

---

## Local Setup & Testing

```powershell
# 1. Create and activate virtualenv
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment
Copy-Item .env.example .env
# Fill in your values in .env (never commit .env or service_account.json)

# 4. Run full test suite
.\.venv\Scripts\python -m pytest -v

# 5. Start local server
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> **Note:** Never open, log, commit, or print `.env` or `service_account.json`. Both are excluded in `.gitignore`.

---

## Environment Variables

See [.env.example](.env.example) for the complete list:

- **Meta / Webhooks:** `META_VERIFY_TOKEN`, `META_APP_SECRET`, `INSTAGRAM_APP_SECRET`, `META_GRAPH_API_VERSION` (default `v27.0`)
- **WhatsApp:** `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`
- **Instagram:** `INSTAGRAM_ACCESS_TOKEN`, `INSTAGRAM_USER_ID`, `INSTAGRAM_GRAPH_BASE_URL` (default `https://graph.instagram.com`; use `https://graph.facebook.com` with `EAA...` tokens)
- **LLM:** `GEMINI_API_KEY`, `LLM_PROVIDER` (`google_genai`), `LLM_MODEL` (`gemini-3.5-flash-lite`)
- **Google:** `GOOGLE_APPLICATION_CREDENTIALS` or `GOOGLE_SERVICE_ACCOUNT_JSON_B64`, `GOOGLE_CALENDAR_ID`, `GOOGLE_SHEET_ID`
- **Database:** `DATABASE_URL` (`sqlite:///bot.db` locally; Neon pooled PostgreSQL URI on Render)
- **Telegram:** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_WEBHOOK_SECRET`
- **Support & Ops:** `SUPPORT_PHONE` (`+91 9196047377`), `SUPPORT_EMAIL` (`support@lumiraptors.com`), `HANDOVER_AUTO_RESUME_HOURS` (`12`), `PORT` (`8000`)
- **Templates & Reminders:** `WHATSAPP_TEMPLATE_LANG` (`en`), `WA_TPL_BOOKING_CONFIRMED`, `WA_TPL_BOOKING_REMINDER`, `WA_TPL_BOOKING_RESCHEDULED`, `WA_TPL_BOOKING_CANCELLED`, `REMINDER_HOURS_BEFORE` (`24,1`)

---

## Deployment & Maintenance

- Deployment instructions (Render + Neon, Docker Compose + Caddy, Meta & Google setup, WhatsApp templates): see [DEPLOY.md](DEPLOY.md).
- Day-2 updates (knowledge base, offers, hours, LLM swap, secret rotation, rollout): see [UPDATE_GUIDE.md](UPDATE_GUIDE.md).

---

## Current Test Status

Latest full run (`pytest -v`): **93 passed** across all 6 test modules.
