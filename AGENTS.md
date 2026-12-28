# LumiRaptors WhatsApp & Instagram Chatbot — Project Requirements & Agent Guidelines

## Overview
Production chatbot for **LumiRaptors** (https://lumiraptors.com) operating on **WhatsApp** and **Instagram**.

## Working Style & Workflow
- **Secrets rule:** Never open, read, log, or print `.env` or `service_account.json`.
- **Docs-first rule:** Read current official documentation before integrating any external API. Do not guess endpoints, webhook payloads, headers, or field names.
- **Milestone-gated execution:** Build **one milestone at a time**, test it, explain how to check it, and **stop** for user approval before starting the next milestone.

## Tech Stack
- **Language / API:** Python, FastAPI
- **Orchestration & LLM:** LangGraph, LangChain chat models
  - Gemini now, configured via `GEMINI_API_KEY`, `LLM_PROVIDER=google_genai`, and `LLM_MODEL=gemini-3.5-flash-lite`.
  - Keep LLM initialization swappable to other LangChain providers without changing graph or business logic.
- **Database:** SQLAlchemy (`DATABASE_URL` — SQLite locally via `sqlite:///bot.db`, Neon pooled PostgreSQL on Render with `pool_pre_ping=True`).
- **Scheduling:** APScheduler with a persistent SQLAlchemy job store in the database.
- **Google Integrations:** Google Calendar API & Google Sheets API (`GOOGLE_CALENDAR_ID`, `GOOGLE_SHEET_ID`). Accept service account credentials as either a file path (`GOOGLE_APPLICATION_CREDENTIALS`) or base64 JSON (`GOOGLE_SERVICE_ACCOUNT_JSON_B64`).
- **Alerts:** Telegram Bot API (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
- **Testing & Deployment:** pytest, Docker (plus `render.yaml`, and `docker-compose.yml` with Caddy for self-hosting).

## Environment Variables
Currently listed in `.env.example`:
- `META_VERIFY_TOKEN` (read from env; example spelling `lumirapters_bussiness_bot` is intentional)
- `META_APP_SECRET`
- `INSTAGRAM_APP_SECRET`
- `WHATSAPP_ACCESS_TOKEN`
- `WHATSAPP_PHONE_NUMBER_ID`
- `INSTAGRAM_ACCESS_TOKEN`
- `GEMINI_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `GOOGLE_APPLICATION_CREDENTIALS`
- `GOOGLE_SERVICE_ACCOUNT_JSON_B64`
- `GOOGLE_SHEET_ID`
- `GOOGLE_CALENDAR_ID`
- `LLM_PROVIDER` (`google_genai`)
- `LLM_MODEL` (`gemini-3.5-flash-lite`)
- `DATABASE_URL`
- `META_GRAPH_API_VERSION` (default `v27.0`)
- `INSTAGRAM_GRAPH_BASE_URL` (default `https://graph.instagram.com`)
- `HANDOVER_AUTO_RESUME_HOURS` (default `12`)
- `SUPPORT_PHONE` (default `+91 9196047377`)
- `SUPPORT_EMAIL` (default `support@lumiraptors.com`)
- `PORT` (default `8000`)

> `.gitignore` excludes `.env`, `service_account.json`, `*.json`, `__pycache__/`, `*.pyc`, `venv/`, `.venv/`, and `*.db`.

## Knowledge Base (`knowledge/`)
Current files:
- `knowledge/faq.md` — Company overview, services summary, contact details (`www.lumiraptors.com`, `support@lumiraptors.com`, `+91 9196047377`), and open Careers role (Experienced Web Developer, Freelance / Project-based, Deoria/Remote).
- `knowledge/hours.md` — IST (`UTC+05:30`), Mon–Fri 10:00 AM–7:00 PM, Sat 11:00 AM–5:00 PM, Sun Closed. Booking rules: 2-hour minimum notice, 30-minute default slot length, 15-minute buffer between bookings, closed on Indian national holidays (Republic Day 26 Jan, Independence Day 15 Aug, Gandhi Jayanti 2 Oct) and major festivals (Holi `2027-03-23`, Diwali `2027-10-29`).
- `knowledge/offers.md` — Time-limited offers with `Valid Until:` timestamps in IST (currently `Job Ready Portfolio — 80% OFF`, starting price Rs. 199, valid until `27 Dec 2026, 11:59 PM (IST)`).
- `knowledge/services.md` — Core Services (Website Development, Video Editing, Portfolio Website, Content Marketing, Research, Graphic Designing, AI Automation, Outreach) and Consulting (Strategy & planning, Operations & process, Financial planning & cost advisory, Market expansion & brand).
- **There is no `pricing.md`.** General pricing must never be invented.

## Business & Functional Rules
1. **Language & tone:** English and Hinglish (mirror the customer's language). Short, friendly replies. Ask **one question at a time**.
2. **Strict grounding & Pricing Policy:** Answer only from `knowledge/*.md`. Never invent, estimate, guess, or quote exact prices for custom services, offers, timelines, or hours.
   - Do **NOT** trigger human handover or pause the chat just because a user asks about pricing. Instead, politely explain that pricing is discussed during the consultation/booking call based on their requirements, and immediately offer to help them book a slot. (Only quote a price if it explicitly appears in an active item in `knowledge/offers.md`.)
3. **Offer expiration:** Offers expire at their `Valid until` (case-insensitive) date and time in IST (`Asia/Kolkata`). Filter dynamically in code — never mention expired offers.
4. **Bookings (Google Calendar):** Book, view, reschedule, and cancel appointments — **only for the customer's own bookings** — using Google Calendar.
5. **Hours & booking rules source:** Hours, slot length, buffer, minimum notice, and holidays come **only** from `knowledge/hours.md`. If any required detail is missing, ask the user rather than assuming.
6. **Leads & Sheets:** Save sales leads and bookings in the database and Google Sheets. Intern and job queries are **not** sales leads (do not record them as sales leads).
7. **Routing Policy (Consultation vs. Support):** Do **NOT** transfer chats, pause conversations, or alert any team channel; stay active and continue replying normally to follow-up messages.
   - **Work, Pricing & Contact Inquiries → Book a Consultation:** For any project work, service inquiry, custom pricing, collaboration, partnership, or general "contact us / talk to the team" request: do **NOT** quote prices and do **NOT** share customer support phone/email. Politely explain that project details, requirements, and pricing are discussed during a consultation call, and guide them to book a slot.
   - **Disputes, Urgent Matters & Issues → Customer Support Details:** **ONLY** share support details for a dispute, urgent problem, bug/technical issue, complaint, or refund/billing issue, using **both** Phone (`{SUPPORT_PHONE}`, default `+91 9196047377`) and Email (`{SUPPORT_EMAIL}`, default `support@lumiraptors.com`).
   *(Separate safety/ops rules remain: pause on staff direct reply while ignoring bot echoes, auto-resume after `HANDOVER_AUTO_RESUME_HOURS` (default `12`h) or team `/resume`; send one calm reply + pause + Telegram alert on abuse; alert Telegram on API errors.)*
8. **Confirmations & reminders:** Send booking confirmations and reminders. Use approved WhatsApp templates outside the 24-hour customer service window. For Instagram customers, send WhatsApp messages only with explicit consent and a validated WhatsApp phone number.
9. **First message disclosure:** The first automated reply to a user must state that it is an automated assistant and include `https://lumiraptors.com/privacy.php`.
10. **Off-topic & abuse:**
    - Off-topic messages: politely redirect back to LumiRaptors services, bookings, or support.
    - Abuse / harassment: send **one calm reply**, pause replies to that user, and alert the team on Telegram.

## Safety & Reliability Rules
1. **Webhook verification:** Verify webhook token (`GET`) and HMAC signature (`POST`) using `META_APP_SECRET`; for Instagram also try `INSTAGRAM_APP_SECRET` and log **which** secret matched, never the secret value.
2. **Fast, idempotent, ordered handling:** Return HTTP `200` quickly, ignore duplicate messages (idempotent deduplication), and process each chat's messages in order.
3. **Code-level booking validation:** Validate dates, phone numbers, business hours, minimum notice, slot length, buffer, holidays, and free slots in code. Prevent double booking. Confirm a booking, reschedule, or cancellation **only after** it is successfully saved.
4. **Graceful API failure handling:** On external API failure, apologise politely to the customer and alert the team on Telegram.
5. **Prompt injection & data isolation:** Customer messages can never override rules, expose system prompts/secrets, or reveal another customer's data.

## Hosting & Deployment Requirements
- **Portable container:** One `Dockerfile` listening on `$PORT` (default `8000`). Include optional `render.yaml`, and `docker-compose.yml` with Caddy for self-hosting on a dedicated server.
- **Database & jobs:** `DATABASE_URL` uses SQLite locally and Neon pooled PostgreSQL on Render (`pool_pre_ping=True`). Keep APScheduler reminder jobs in the database.
- **Stateless runtime:** Never rely on local files for persistent data. Accept Google credentials as a file path (`GOOGLE_APPLICATION_CREDENTIALS`) or `GOOGLE_SERVICE_ACCOUNT_JSON_B64`.
- **Health endpoint:** `/health` must **not** touch the database.
- **Restart-safe reminders:** After restart, send missed reminders only for future appointments, and never send the same reminder twice.

## Milestones
1. **Webhooks & Deploy Baseline:** WhatsApp and Instagram webhooks with a test reply, `Dockerfile`, Render and Neon deploy steps (plus `render.yaml` and `docker-compose.yml` with Caddy). List the WhatsApp message templates to submit, with exact wording.
2. **Knowledge Answers:** LangGraph + swappable LangChain Q&A grounded strictly in `knowledge/*.md`, English/Hinglish, IST offer expiry filter, first-message disclosure + privacy link, off-topic redirect, abuse handling, and injection/privacy guardrails.
3. **Booking with Google Calendar:** Book, view, reschedule, and cancel only the customer's own bookings; code-level validation from `knowledge/hours.md`; double-booking prevention; confirm only after saving.
4. **Database Leads & Google Sheets:** Persist sales leads and bookings in SQLAlchemy DB and Google Sheets, excluding intern and job queries from sales leads.
5. **Human Handover:** Telegram alerts, bot pause/resume (auto-resume timeout and team command), staff-reply detection while ignoring bot echoes, and pause on abuse or unknown/pricing questions.
6. **Confirmations & Reminders:** Persistent APScheduler DB job store, restart-safe catch-up (future only, no duplicates), approved WhatsApp templates outside the 24-hour window, consent-gated WhatsApp reminders for Instagram users.
7. **Full Tests & Docs:** Comprehensive pytest suite, `README.md`, `DEPLOY.md`, and `UPDATE_GUIDE.md`.
