# WhatsApp (Wolves academy only)

One click sends an approved template to every player of a group, one API call per recipient. No chatbot.
Code: `feat_whatsapp.py`, `i18n_x_whatsapp.py`, `templates/whatsapp.html|wa_preview.html|wa_history.html`, tests `tests/test_f_whatsapp.py`.

## Flow
`/whatsapp` (connection, templates, pick group+template) -> `/whatsapp/preview` (recipients, per-message and total USD, confirm token)
-> `/whatsapp/send` (token must match group, template, recipient count and recipient list; single use via UNIQUE nonce) -> `/whatsapp/history/<id>`.
Skips: no valid Jordan mobile (`9627[789]xxxxxxx`, stored as E.164 digits), `players.wa_opt_out=1`, numbers shared by siblings (one message per number, names joined in `player_name`).
Cap 150 recipients per send; 50 ms between calls; the loop only sends items still `queued`; a failed recipient never stops the rest.
Send row + items are written in one `db.atomic` block. Without token + phone number id the `DryRunProvider` runs (logs only).

## Built-in templates (create in Meta with exactly these names, language `ar`)
A saved template with the same name overrides the built-in entry.

`training_reminder` (category Utility), `{{1}}` player name, `{{2}}` group name, `{{3}}` tomorrow's session time:

```
مرحبا، تذكير من أكاديمية وولفز: حصة {{1}} مع مجموعة {{2}} بكرا الساعة {{3}}. بنستناكم.
```

`academy_notice` (tournament / group notice; submit as Marketing, which is how the cost is estimated), `{{1}}` player name, `{{2}}` group name, `{{3}}` the text typed on `/whatsapp`:

```
مرحبا، إشعار من أكاديمية وولفز لأهل اللاعب {{1}} في مجموعة {{2}}: {{3}}. للاستفسار تواصلوا معنا.
```

## Group reminder button
On Groups (Wolves, admin) the send icon opens `/whatsapp/remind/<group>`: preview, then one "Send N messages" button. Nothing is offered when the group has no session tomorrow (including cancelled days) or the session has no time. Only players who train that weekday and are not frozen are included.

## Who receives
Each send is to **Parents** (default) or **Players**, chosen on the preview and recorded in history (`wa_sends.audience`). Players = the player's own number (`phone`) only; no number or a number marked "don't contact" is skipped. Parents = each player's receiving parent, set on the profile:
`players.contact_pref`: empty = father (`guardian_phone`), else mother (`parent2_phone`); `father`, `mother`, `both`, `player` (`phone`). `father_no_contact` / `mother_no_contact` and opt-out win over the preference and the Parents/Players choice: the blocked numbers are collected from every player (any group or status), so a sibling never brings one back. Opt-out blocks all of that player's numbers. The player's own number is used only for a Players send, or when the profile already says `player`. One copy per number per send.

## Duplicate protection
`wa_sends.dedupe_key` (unique) = group + template + date + audience (tomorrow for the reminder, today otherwise; templates with `details` also include the text). A repeat is refused unless every message of the earlier attempt failed. A send interrupted mid-way keeps its `queued` rows and stays blocked, since delivery is unknown.

## Verified against current Meta docs (developers.facebook.com, at build time)
- Send: `POST https://graph.facebook.com/{version}/{phone_number_id}/messages`, `Authorization: Bearer <token>`; body `messaging_product=whatsapp, recipient_type=individual, to, type=template, template{name, language{code}, components[{type=body, parameters[{type=text,text}]}]}`; response `messages[0].id`.
- Embedded Signup is v4 only (v2/v3 deprecated 15 Oct 2026). Tech Provider flow: browser returns a one-time `code` (+ `phone_number_id`, `waba_id` from the session message event); the server exchanges it with `GET /oauth/access_token?client_id&client_secret&code` (server-to-server), then `POST /{waba_id}/subscribed_apps` with the business token. A new number must also be registered: `POST /{phone_number_id}/register` with `{messaging_product, pin}`; the Connect section takes the 6-digit PIN and does it (leave empty for a number already registered). Last, the business adds a payment method in WhatsApp Manager > Overview.
- Pricing: per delivered message since 1 Jul 2025; categories marketing, utility, authentication (templates) and service. Jordan sits in "Rest of Middle East"; Meta's page does not print the rate. `RATES` (utility 0.0091, marketing 0.0392 USD) come from the owner's brief and third-party cards that agree on them. Re-check Meta's rate card (CSV/PDF on the pricing page); marketing rose on 1 Oct 2026. Re-checked 23 Dec 2026: Meta's pricing page confirms Jordan is in "Rest of Middle East" but prints no amount, so `RATES` is unchanged and still not confirmed from an authoritative source.
- Graph version: docs examples use v21.0 (some pages v25-v27). Default `v21.0`, override with `WA_GRAPH_VERSION`.
- Not found in the docs I could read: parameter-text restrictions and the status webhook list. The code applies the known rules (no newlines/tabs, no 4+ spaces, non-empty, 60 chars) and handles `sent|delivered|read|failed`.

## Owner setup checklist
1. Meta Business verified, app set up as Tech Provider, WhatsApp product added, Embedded Signup configuration created (note its Configuration ID).
2. Create templates in the Wolves WhatsApp account (utility for reminders, marketing for promotions) and wait for approval. Body variables map in order to `player_name`, `group_name`, `session_time`.
3. Vercel env vars (names only): `META_APP_ID`, `META_APP_SECRET`, `WA_ES_CONFIG_ID`, `WA_VERIFY_TOKEN`; optional `WA_GRAPH_VERSION`.
   Alternative without embedded signup: `WA_ACCESS_TOKEN`, `WA_PHONE_NUMBER_ID`, `WA_WABA_ID` (env wins over the stored token).
4. Meta app > WhatsApp > Configuration: callback URL `https://<your-domain>/whatsapp/webhook`, verify token = `WA_VERIFY_TOKEN`, subscribe to `messages`.
5. Add the domain to the app's allowed domains / JS SDK settings so the Connect button works.
6. Billing set up on the WhatsApp Business Account: the academy pays Meta directly, with its own card. Save templates (exact name + language) on `/whatsapp`, then test with a small group.

## Notes
- The stored token lives in the Wolves `settings` JSON (also in backups); it is never rendered (last 4 chars only) or logged.
- A send runs inside one request; on Vercel keep groups small or raise the function timeout.
- The webhook has no session: it accepts only a valid `X-Hub-Signature-256` (HMAC-SHA256 with `META_APP_SECRET`, constant-time) and writes via `use_academy("wolves")`.
