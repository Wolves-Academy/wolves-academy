# WhatsApp (Wolves academy only)

One click sends an approved template to every player of a group, one API call per recipient. No chatbot.
Code: `feat_whatsapp.py`, `i18n_x_whatsapp.py`, `templates/whatsapp.html|wa_preview.html|wa_history.html`, tests `tests/test_f_whatsapp.py`.

## Flow
`/whatsapp` (connection, templates, pick group+template) -> `/whatsapp/preview` (recipients, per-message and total USD, confirm token)
-> `/whatsapp/send` (token must match group, template, recipient count and recipient list; single use via UNIQUE nonce) -> `/whatsapp/history/<id>`.
Skips: no valid Jordan mobile (`9627[789]xxxxxxx`, stored as E.164 digits), `players.wa_opt_out=1`, numbers shared by siblings (one message per number, names joined in `player_name`).
Cap 500 recipients per send; 50 ms between calls; the loop only sends items still `queued`; a failed recipient never stops the rest.
Send row + items are written in one `db.atomic` block. Without token + phone number id the `DryRunProvider` runs (logs only).

## Verified against current Meta docs (developers.facebook.com, at build time)
- Send: `POST https://graph.facebook.com/{version}/{phone_number_id}/messages`, `Authorization: Bearer <token>`; body `messaging_product=whatsapp, recipient_type=individual, to, type=template, template{name, language{code}, components[{type=body, parameters[{type=text,text}]}]}`; response `messages[0].id`.
- Embedded Signup is v4 only (v2/v3 deprecated 15 Oct 2026). Tech Provider flow: browser returns a one-time `code` (+ `phone_number_id`, `waba_id` from the session message event); the server exchanges it with `GET /oauth/access_token?client_id&client_secret&code` (server-to-server), then `POST /{waba_id}/subscribed_apps` with the business token. Phone registration (`POST /{phone_number_id}/register`, 6-digit PIN) is a one-time owner step.
- Pricing: per delivered message since 1 Jul 2025; categories marketing, utility, authentication (templates) and service. Jordan sits in "Rest of Middle East"; Meta's page does not print the rate. `RATES` (utility 0.0091, marketing 0.0392 USD) come from the owner's brief and third-party cards that agree on them. Re-check Meta's rate card (CSV/PDF on the pricing page); marketing rose on 1 Oct 2026.
- Graph version: docs examples use v21.0 (some pages v25-v27). Default `v21.0`, override with `WA_GRAPH_VERSION`.
- Not found in the docs I could read: parameter-text restrictions and the status webhook list. The code applies the known rules (no newlines/tabs, no 4+ spaces, non-empty, 60 chars) and handles `sent|delivered|read|failed`.

## Owner setup checklist
1. Meta Business verified, app set up as Tech Provider, WhatsApp product added, Embedded Signup configuration created (note its Configuration ID).
2. Create templates in the Wolves WhatsApp account (utility for reminders, marketing for promotions) and wait for approval. Body variables map in order to `player_name`, `group_name`, `session_time`.
3. Vercel env vars (names only): `META_APP_ID`, `META_APP_SECRET`, `WA_ES_CONFIG_ID`, `WA_VERIFY_TOKEN`; optional `WA_GRAPH_VERSION`.
   Alternative without embedded signup: `WA_ACCESS_TOKEN`, `WA_PHONE_NUMBER_ID`, `WA_WABA_ID` (env wins over the stored token).
4. Meta app > WhatsApp > Configuration: callback URL `https://<your-domain>/whatsapp/webhook`, verify token = `WA_VERIFY_TOKEN`, subscribe to `messages`.
5. Add the domain to the app's allowed domains / JS SDK settings so the Connect button works.
6. Billing set up on the WhatsApp Business Account. Save templates (exact name + language) on `/whatsapp`, then test with a small group.

## Notes
- The stored token lives in the Wolves `settings` JSON (also in backups); it is never rendered (last 4 chars only) or logged.
- A send runs inside one request; on Vercel keep groups small or raise the function timeout.
- The webhook has no session: it accepts only a valid `X-Hub-Signature-256` (HMAC-SHA256 with `META_APP_SECRET`, constant-time) and writes via `use_academy("wolves")`.
