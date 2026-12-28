# Update & Maintenance Guide — LumiRaptors Chatbot

How to safely update knowledge content, business hours, offers, LLM models, templates, and secrets without breaking production.

---

## 1. Updating Knowledge Base (`knowledge/*.md`)

All customer-facing Q&A is grounded strictly in `knowledge/*.md`. There is intentionally **no `pricing.md`** — general pricing must never be invented.

| File | What It Controls |
| --- | --- |
| `knowledge/faq.md` | Company overview, summary, contact details, and open Careers roles (jobs/internships are excluded from sales leads). |
| `knowledge/services.md` | Core Services and Consulting offerings. |
| `knowledge/offers.md` | Time-limited offers with IST `Valid Until:` timestamps. |
| `knowledge/hours.md` | Timezone, **all 7 days** of business hours, minimum notice, slot length, buffer, and optional holidays. |

> **Important:** The `Dockerfile` copies `knowledge/` into the image at build time, so after editing any `knowledge/*.md` file, run tests, commit/push, and **redeploy** (Render) or **rebuild** (`docker compose up -d --build`).

---

## 2. Adding or Expiring Offers (`knowledge/offers.md`)

1. Add each offer as a `## Offer Title` section with a `Valid Until:` field (case-insensitive) in **IST**:
   ```markdown
   ## New Year Portfolio Offer — 50% OFF
   - **Service:** Portfolio Website
   - **Discount:** 50% OFF
   - **Starting Price:** Rs. 499
   - **Valid Until:** 15 Jan 2027, 11:59 PM (IST)
   ```
2. `app/knowledge.py` automatically parses and filters offers against the current `Asia/Kolkata` clock:
   - Offers past `Valid Until:` are excluded from the LLM prompt immediately.
   - Offers with missing or unparseable `Valid Until:` fail closed (hidden from customers).
3. Run `.\.venv\Scripts\python -m pytest tests/test_knowledge.py -v` to verify.

---

## 3. Updating Business Hours, Slot Rules, or Holidays (`knowledge/hours.md`)

1. **Always include all 7 days** (e.g., keep `- **Sunday:** Closed`). Omitting any day causes `BookingRulesError` on every booking call.
2. Keep the exact bullet format:
   ```markdown
   - **Timezone:** IST (UTC+05:30)
   - **Monday – Friday:** 10:00 AM – 5:00 PM
   - **Saturday:** 11:00 AM – 5:00 PM
   - **Sunday:** Closed

   ## Booking Rules
   - **Minimum notice:** At least 2 hours in advance
   - **Default slot length:** 30 minutes
   - **Buffer between bookings:** 15 minutes
   ```
3. **Optional holidays:** To re-enable holiday closures, add a `- **Holidays:**` list under `## Booking Rules`:
   ```markdown
   - **Holidays:** Closed on Indian national holidays and major festivals:
     - Republic Day: 26 Jan (every year)
     - Holi: 2027-03-23
     - Independence Day: 15 Aug (every year)
     - Gandhi Jayanti: 2 Oct (every year)
     - Diwali: 2027-10-29
   ```
4. **Update tests if hours/holidays change:** Update assertions in [tests/test_booking.py](tests/test_booking.py) (`test_load_booking_rules_from_real_hours_md`, `test_date_and_slot_validation_rules`, `test_multiturn_book_view_reschedule_cancel_flow`) and [tests/test_knowledge.py](tests/test_knowledge.py) (`test_offer_expiry_filter_respects_ist_clock`).

---

## 4. Updating Service Menu Names (WhatsApp & Instagram)

If you add, rename, or remove a service in `knowledge/services.md`, also update:
- `INSTAGRAM_WELCOME_SERVICES` and `WHATSAPP_SERVICE_ROWS` in [app/guardrails.py](app/guardrails.py)
  - Keep WhatsApp **≤ 10 rows total** (booking picker appends `Exit Booking`, so max **9** service rows on WhatsApp).
  - Row `title` max **24 characters**; `description` max **72 characters**.
- `_KNOWN_SERVICES` / `_SERVICE_ALIASES` in [app/booking_flow.py](app/booking_flow.py) so typed/tapped selections normalize cleanly.

---

## 5. Swapping the LLM Provider or Model

No graph or business-logic changes are required:
1. Update `LLM_PROVIDER` and `LLM_MODEL` in your environment variables (e.g., `google_genai` + `gemini-3.5-flash-lite`, or another LangChain provider installed in `requirements.txt`).
2. Supply that provider's API key env var (`GEMINI_API_KEY`, `OPENAI_API_KEY`, etc.).
3. Note: For `gemini-3.5-flash-lite`, do **not** pass custom sampling args (`temperature`, `top_p`, `top_k`) in [app/llm.py](app/llm.py).
4. `app/graph.py` automatically tries `with_structured_output(StructuredBotReply)` and falls back to the 4-stage parser + hard outbound guardrail if a provider doesn't support structured output.

---

## 6. Changing Reminder Timing or WhatsApp Templates

- **Reminder offsets:** Edit `REMINDER_HOURS_BEFORE` (comma-separated hours, default `24,1`). Existing future jobs remain safe due to the `sent_reminders` idempotency ledger.
- **Template names/language:** If you approve renamed templates in Meta WhatsApp Manager, update `WHATSAPP_TEMPLATE_LANG`, `WA_TPL_BOOKING_CONFIRMED`, `WA_TPL_BOOKING_REMINDER`, `WA_TPL_BOOKING_RESCHEDULED`, and `WA_TPL_BOOKING_CANCELLED`. Keep all 5 positional body parameters in the exact order: Name, Service, Date, Time, Booking ID.

---

## 7. Rotating Secrets Safely

- **Never** edit secrets into git, logs, or chat messages.
- Update the secret in Render Environment (or server `.env`) and restart/redeploy:
  - `WHATSAPP_ACCESS_TOKEN` / `INSTAGRAM_ACCESS_TOKEN`
  - `META_APP_SECRET` / `INSTAGRAM_APP_SECRET` / `META_VERIFY_TOKEN`
  - `GEMINI_API_KEY`
  - `GOOGLE_SERVICE_ACCOUNT_JSON_B64` (create new key → encode → update → deploy → delete old key in GCP)
  - `TELEGRAM_BOT_TOKEN` / `TELEGRAM_WEBHOOK_SECRET` (re-run `setWebhook` after changing)
  - `DATABASE_URL`

---

## 8. Standard Release Checklist

```powershell
# 1. Run full test suite locally
.\.venv\Scripts\python -m pytest -v

# 2. Check git status — confirm .env, service_account.json, and *.db are NOT staged
git status

# 3. Commit and push (triggers auto-deploy on Render)
git add <changed-files>
git commit -m "Describe update clearly"
git push
```

For self-hosted servers:
```bash
git pull
docker compose up -d --build
docker compose logs --tail=50 app
```

After rollout, check `GET /health` returns `200 {"status": "ok"}` and send one quick test message on WhatsApp and Instagram.
