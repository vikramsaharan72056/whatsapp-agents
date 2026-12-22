# WhatsApp agents: PIOLET orders and doctor prescriptions

One Python service that answers two WhatsApp business numbers:

* **Exercise 1. PIOLET order assistant.** A site manager asks for building
  boards by text or voice note. The assistant works out the product, board
  count, price and stock, sends a numbered quote, replaces it when the request
  changes, and reserves stock when the customer confirms.
* **Exercise 2. Doctor's prescription sender.** A patient sends a lab result
  as a PDF. The service works out who sent it, finds the prescription the doctor
  approved for that patient, and sends it back in the same conversation, once
  and only to the right person.

Stack: Python 3.12, FastAPI, SQLAlchemy 2 + Alembic (Postgres in production,
SQLite locally), WhatsApp through Meta's Cloud API or Twilio (the free
Twilio Sandbox is enough for the demo), any OpenAI-compatible LLM (Ollama with
`qwen2.5:7b` during development, or OpenAI with an API key), faster-whisper for
voice notes, Cloud Run.

**The demo needs no paid account or API key** (agreed with the team for this
exercise):

| Need | Free option used |
|---|---|
| WhatsApp | Twilio's free trial and its WhatsApp Sandbox: [steps](#demo-on-real-whatsapp-with-a-free-twilio-account) |
| LLM | [Ollama](https://ollama.com) with `qwen2.5:7b`, on the demo machine. The default; no key |
| Speech to text | faster-whisper, on the demo machine. No key |
| Lab results and prescriptions | dummy PDFs in [samples/](samples/) |

OpenAI and Meta's Cloud API work too, with configuration only, but need paid
or verified accounts.

> **Which WhatsApp path is proven.** **Meta's Cloud API** is the path tested
> end to end on real WhatsApp (the brief's text scenario, from a phone). The
> **Twilio Sandbox** is the free option: covered by 11 automated tests and a
> credentials check against a real Twilio account, but **not yet run end to
> end**, because Twilio only lets the Sandbox forward messages to a server
> from its legacy Console, which some new accounts cannot open (details in
> [the Twilio steps](#demo-on-real-whatsapp-with-a-free-twilio-account), step 2).

## Where each deliverable is

| Deliverable | Location |
|---|---|
| Exercise 1: PIOLET assistant | [app/piolet/](app/piolet/), catalogue in [config/piolet_catalogue.yaml](config/piolet_catalogue.yaml) |
| Exercise 2: prescription sender | [app/doctor/](app/doctor/), registry in [config/prescriptions.yaml](config/prescriptions.yaml) |
| Shared WhatsApp layer (webhook, signature, client) | [app/whatsapp/](app/whatsapp/): Meta in `client.py`/`webhook.py`, Twilio in `twilio.py`/`twilio_webhook.py` |
| Inbox: deduplication, ordering, send-once | [app/inbox/](app/inbox/) |
| Terraform for Google Cloud | [infra/main.tf](infra/main.tf) |
| CI/CD pipeline (GitHub Actions) | [.github/workflows/ci.yml](.github/workflows/ci.yml) |
| Container image | [Dockerfile](Dockerfile), [docker-compose.yml](docker-compose.yml) |
| Database migrations | [migrations/](migrations/) |
| Tests (140) | [tests/](tests/), Terraform tests in [infra/tests/](infra/tests/) |
| LLM evaluation against the real model | [scripts/eval_agent.py](scripts/eval_agent.py) |
| WhatsApp simulator, demo reset, lab-result review, Meta setup check, recovery sweep, prescription hash | [scripts/](scripts/) |

## Architecture

```
WhatsApp Cloud API
      │  POST /webhook (signed)                      ▲ replies, documents
      ▼                                              │
┌──────────────────────── FastAPI service ───────────┼───────────────┐
│ webhook: check X-Hub-Signature-256, parse, answer 200 at once      │
│    │                                                │               │
│    ▼                                                │               │
│ inbox: store message (unique wamid) ─► background ─► outbox:        │
│        route by receiving number         task        one row per    │
│                                                      reply, unique  │
│        ┌──────────────┴──────────────┐               key, sent once │
│        ▼                             ▼                              │
│  PIOLET assistant              Doctor assistant                     │
│  voice ─► faster-whisper       PDF ─► stored for the practice       │
│  confirm / cancel: fixed rules sender number ─► approved entry      │
│  else: LLM agent with tools    name in lab result ─► same patient   │
│    search_catalogue            delivery row (unique) ─► send PDF    │
│    calculate_quantity                                               │
│    check_stock                 No LLM: every step has one right     │
│    create_quote ─► code prices answer.                              │
│    ask_customer                                                     │
└──────────────────────────────┬──────────────────────────────────────┘
                               ▼
              Postgres: messages, quotes, reservations, deliveries
```

### How one message is processed

1. **Webhook** ([app/whatsapp/webhook.py](app/whatsapp/webhook.py)). Verifies
   Meta's HMAC signature on the raw body (constant-time compare), stores each
   message, answers `200` immediately and continues in a background task. Meta
   retries anything slower or non-2xx.
2. **Inbox** ([app/inbox/service.py](app/inbox/service.py)). `wamid` is
   unique, so a redelivered webhook is a no-op. Messages from one sender are
   processed one at a time, in order, across instances (a Postgres advisory
   lock per sender). Slow work (media download, transcription) runs outside
   the database transaction. The decision and the outgoing message rows are
   then saved in **one** transaction.
3. **Outbox.** Each reply has a unique idempotency key. A worker claims a row
   with a conditional `UPDATE` (`pending → sending`) before calling WhatsApp,
   so two workers never send the same row. A failure where WhatsApp certainly
   did not get the message (no connection, an error response) is `failed` and
   may be retried. A timeout after the request left, or a crash mid-send, is
   `unknown` and is **never resent automatically**: WhatsApp has no
   idempotency key, so resending could deliver twice. Replies are therefore
   sent **at most once**; `unknown` rows are flagged for a person.
4. **Recovery.** Since a redelivered webhook is a no-op, nothing else would
   pick up a message whose instance died mid-way. Every instance runs a sweep
   each minute ([`Inbox.recover`](app/inbox/service.py)): a message stuck for
   15 minutes is processed again from its first unfinished step (it never
   creates a second quote or reservation), a send stuck in `sending` becomes
   `unknown`, and sends that failed with a retryable error are retried (3
   attempts). After 3 attempts a message gets the apology reply.

### Exercise 1: what the LLM does and does not do

The model works out *what the customer wants*. Code does everything that has a
right answer:

* **Quantities and prices** are calculated in code
  ([app/piolet/pricing.py](app/piolet/pricing.py)) with `Decimal`, rounding up
  to whole boards (7 m² of 3 m² boards = 3 boards = €27.60). The quote text the
  customer receives is built from stored quote lines, never from model output.
* **Confirm and cancel** ("I confirm quote 2", "Cancel", French included, and
  voice transcripts such as "quote two") are matched by fixed rules
  ([app/piolet/intents.py](app/piolet/intents.py)). Placing or dropping an
  order is never left to a model's interpretation. A plain "yes", "ok",
  "oui d'accord" or 👍 (with or without "please"/"merci") confirms too; "thanks",
  "merci", "great" or "perfect" alone do not, since thanking for a quote is
  not ordering. It only counts when the last message the
  customer received was the quote asking to confirm; after a question such as
  "large-format or compact?", "yes" is just an answer. A negation stops a
  command only when it governs it: "don't confirm" does nothing, "No, cancel
  it, I don't need it" cancels.
* **The model cannot claim an order changed.** A plain answer saying an order
  was confirmed, reserved or cancelled is never sent; the customer gets, from
  code, the real state and how to confirm.
* **Stock** is reserved atomically on confirmation: a conditional
  `UPDATE … WHERE stock >= n` per line inside a savepoint, all or nothing. One
  reservation per quote is enforced by a unique key.
* **Quote versions.** A new request supersedes the open quote ("Quote 2 •
  Replaces quote 1"). Confirming a superseded or cancelled quote is refused,
  with the reason.
* **Quotes expire** after `PIOLET_QUOTE_VALID_HOURS` (72 by default): prices
  and stock may have changed since. An expired quote is refused with an
  offer to make a new one.

Guardrails added after testing with the real 7B model
([app/piolet/agent.py](app/piolet/agent.py)), each covered by a test:

| Observed with qwen2.5:7b | Guardrail |
|---|---|
| "five boards" sent as `area_m2=15` | When the customer gave a number but no area unit, an area is rejected and the model is told to use `pieces`. "one"/"une" count as a number only before a board noun ("one standard board"), not in "the compact one"; a reply with no quantity keeps the kind (m² or boards) of the customer's previous message |
| Model shortened "large-format moisture-resistant" and then asked which one | Search returns an explicit `match` / `ambiguous` decision; ties are broken with the customer's own words |
| Asked to reduce the quantity without saying how many were left | A stock shortage ends the turn with a message written by code from the real figures |
| Wrote an imitation quote in plain text ("Total to pay: Calculated for you.") | Plain answers that look like a quote are sent back once, then replaced by a safe reply; past quotes appear in the history only as a one-line note |
| (found in review) could answer "yes" with "Your order is confirmed!" and reserve nothing | Plain "yes" after a quote is a fixed-rule confirmation; a plain answer claiming an order change is replaced by code |

Ambiguity is handled by asking: "moisture-resistant boards" matches both
large-format (HYD) and compact (MINI), so the assistant asks which one.
Catalogue search ([app/piolet/catalogue.py](app/piolet/catalogue.py)) ignores
case and hyphens; generic words such as "large" or "small" are *weak*
keywords that only pick between otherwise equal products, so "a large
quantity of standard boards" is STD, not a question. Prices, names and search
words follow [config/piolet_catalogue.yaml](config/piolet_catalogue.yaml) at
each start; stock is left alone.

### Exercise 2: sending to the right person, once

Rules, in order ([app/doctor/assistant.py](app/doctor/assistant.py)):

1. Only PDF documents are lab results (MIME type or name, then the `%PDF-` header).
2. **Who sent it:** the WhatsApp sender number, which WhatsApp verifies.
3. **Which prescription:** an entry with `approved: true` for that exact number.
4. **Is it really theirs:** the patient's name must appear in the lab result
   (accent and word-order insensitive). This also picks the right prescription
   when two patients share a phone.
5. **Not twice:** `prescription_delivery.prescription_id` is unique, and so is
   the outbound key `prescription:<id>`. A second lab result gets "already
   sent on <date>" **only if WhatsApp accepted the first send**. If that send
   failed, the same row is sent now (still once). If its outcome is unknown,
   the result is held for the practice (`delivery_unknown`): resending could
   duplicate, and "already sent" could be false.
6. **Approved means this file:** an entry may pin the approved PDF with
   `sha256:` (printed by `scripts/prescription_hash.py`). If the file is
   replaced afterwards, that prescription is not sent until the doctor
   approves the new one; other patients are unaffected.

Anything less than a clear match is **held** for the practice: an unknown
number, a name mismatch, a scanned PDF with no text, several candidates, or a
broken registry. The patient always gets the same neutral reply, which reveals
nothing about other patients or about why. Received lab results are stored
under hashed file names; `scripts/lab_results.py --review` lists the ones
waiting for the practice.

**Settings without touching code:** the doctor's number is
`DOCTOR_PHONE_NUMBER_ID`. The prescriptions are a YAML file plus a folder of
PDFs ([config/prescriptions.yaml](config/prescriptions.yaml)), read again on
every message, so edits apply without a restart. On Cloud Run that file and
folder live in a Cloud Storage bucket mounted **read-only** into the
service: the internet-facing service cannot change who gets what, or what
was approved. Received lab results go to a separate bucket that deletes them
after a retention period (90 days by default).

### Production concerns

* **Personal data.** Logs are JSON with an allow-list of fields; phone numbers
  are masked to the last four digits; message bodies, transcripts and file
  contents are never logged. Sentry (optional) collects no personal data at the
  source and a `before_send` scrub removes what remains; the contract is locked
  by [tests/test_sentry_scrub.py](tests/test_sentry_scrub.py).
* **Errors.** Outbound calls raise `TransientError` (429, 5xx, no
  connection; retried with exponential backoff and jitter), `PermanentError`
  (never retried) or, for a message send that may have gone through,
  `DeliveryUnknown` (never retried, see the outbox above). An unexpected failure is reported, recorded on the message, and
  the sender gets one apology message, never silence.
* **Configuration** is validated at startup
  ([app/config.py](app/config.py)): for example, the real WhatsApp transport
  refuses to start without its token, app secret and verify token.
* **Container.** Multi-stage, non-root, health check, the speech model baked
  in (no 460 MB download on a cold start), build SHA at `GET /version`.
  Migrations run as a separate one-off job, not at container start, so
  instances do not race.

## Running it

Prerequisites: [uv](https://docs.astral.sh/uv/), and for the assistant an
OpenAI-compatible LLM:

* **Ollama** (free, local, no key; used for the demo): install
  [Ollama](https://ollama.com), then `ollama pull qwen2.5:7b`. This is the
  default in `.env.example`, so there is nothing to configure. About 5 GB;
  a GPU makes replies faster but is not required.
* **OpenAI** (optional, paid API key): in `.env` set
  `LLM_BASE_URL=https://api.openai.com/v1`, `LLM_MODEL=gpt-4o-mini` and
  `LLM_API_KEY=sk-...`. No code change; the agent only uses standard chat
  completions with tool calls.

```bash
uv sync --extra speech           # speech is optional; without it, voice notes get "please type"
cp .env.example .env             # console transport by default: nothing is sent to WhatsApp
uv run uvicorn --factory app.main:app_factory --port 8000
```

In a second terminal:

```bash
uv run python scripts/simulate.py                       # the brief's PIOLET scenario
uv run python scripts/simulate.py --voice samples/voice/voice-1.wav
uv run python scripts/simulate.py --doctor --sender 33612345678 \
    --document samples/lab_results/lab-jean-dupont.pdf
uv run python scripts/reset_demo.py --yes               # before a demo: stock back, history cleared
```

Production-like, with Postgres and the migration job:
`APP_PORT=8001 docker compose up --build`, then pass
`--url http://localhost:8001` to the simulator.

## Demo on real WhatsApp with a free Twilio account

The way to put both exercises on real WhatsApp for this exercise: a free
Twilio trial account, no Meta business account, no business verification, no
payment method. The Sandbox is a shared Twilio number that each tester joins
once. The LLM is the local Ollama model (see [Running it](#running-it)), so
no other account is needed.

1. Sign up at [twilio.com/try-twilio](https://www.twilio.com/try-twilio)
   (free trial; it asks to verify an email and a phone number).
2. Open the Sandbox in Twilio's **legacy Console**:
   [console.twilio.com/us1/develop/sms/try-it-out/whatsapp-learn](https://console.twilio.com/us1/develop/sms/try-it-out/whatsapp-learn),
   accept the terms and confirm. From your phone, send the `join <two-words>`
   code shown there to the Sandbox number shown (often +1 415 523 8886).
   Each tester does this once.

   Twilio's documentation says the Sandbox can only be configured in the
   legacy Console. The new Console (`1console.twilio.com`) offers trial
   accounts a guided *Try out WhatsApp* flow instead: it gives a different
   number (one tried here was +1 737 250 8034) and lets you join, but has no
   webhook setting, and its replies are Twilio's own auto-reply. An account
   created in the new Console may not reach the legacy Sandbox page at all;
   then use a Twilio account that has the legacy Console, or Meta.
3. Console home › *Account info*: copy the **Account SID** and **Auth Token**.
4. Expose the service. Twilio must reach it over HTTPS; a free tunnel is
   enough: `cloudflared tunnel --url http://localhost:8000` (or
   `ngrok http 8000`) prints a `https://…` address.
5. In `.env`, with the tunnel address and the Sandbox number from step 2:
   ```
   WHATSAPP_TRANSPORT=twilio
   TWILIO_ACCOUNT_SID=AC...
   TWILIO_AUTH_TOKEN=...
   PUBLIC_BASE_URL=https://<tunnel>
   # The Sandbox is one number, so it serves one exercise at a time:
   PIOLET_PHONE_NUMBER_ID=+14155238886   # exercise 1
   DOCTOR_PHONE_NUMBER_ID=               # exercise 2: move the number here instead
   ```
   For exercise 2, also put your own phone number on one entry of
   [config/prescriptions.yaml](config/prescriptions.yaml) (the name on that
   entry must appear in the lab result you send, e.g. Jean Dupont with
   `samples/lab_results/lab-jean-dupont.pdf`).
   `uv run python scripts/check_whatsapp.py` checks the credentials and
   prints the webhook URL. Then start the server:
   `uv run uvicorn --factory app.main:app_factory --port 8000`.
6. Same legacy page, *Sandbox settings › Sandbox configuration*:
   **When a message comes in** = `https://<tunnel>/twilio/webhook`, method
   **POST**. Save.
7. Message the Sandbox number from the phone that joined: the brief's
   messages for exercise 1 (typed or as voice notes), or a lab-result PDF
   for exercise 2. A free tunnel's address changes on each start: update
   `PUBLIC_BASE_URL` and the Sandbox setting each time.

How it differs from Meta, and what the code does about it
([app/whatsapp/twilio.py](app/whatsapp/twilio.py)):

| Twilio | Handling |
|---|---|
| Webhook is form-encoded, signed with `X-Twilio-Signature` (HMAC-SHA1 over the public URL and the sorted parameters) | Checked against `PUBLIC_BASE_URL`, because behind a tunnel the server sees another URL. Unsigned or wrongly signed requests get 401. The signature code is checked against Twilio's own library in the tests. |
| Senders are `whatsapp:+33…` | Reduced to digits, the Meta format, so the doctor registry works with either transport |
| Media is fetched from Twilio's API with the account credentials | Only Twilio media IDs are accepted, so the credentials are never sent to another host |
| Twilio downloads outgoing documents from a public URL instead of taking an upload | Each prescription gets a link signed by the service that expires after 15 minutes; the app serves nothing else |
| Twilio retries a webhook that did not answer in time | Same `MessageSid`, so the inbox's unique key makes the retry a no-op, as with Meta |

With the Twilio transport, only `/twilio/webhook` is exposed; the Meta
webhook is not mounted. Sandbox limits: testers must join first, sessions
end after 72 hours without a message (send `join` again), and trial accounts
have a daily message cap. For production, a Twilio WhatsApp sender (a
registered business number) uses the same code with that number in
`PIOLET_PHONE_NUMBER_ID`.

### Alternative: Meta's WhatsApp Cloud API

Needs a Meta business account; sending stopped once Meta asked for a
payment method and business verification (see *Steps proposed but not run*).
These are the steps that were followed for the real-WhatsApp test listed in
*Commands actually run*
(Meta dashboard as of December 2026; Meta renames these pages often).

1. At [developers.facebook.com](https://developers.facebook.com), *Create app*
   with the use case **Connect with customers through WhatsApp**, and create
   or pick a business portfolio. A brand-new Facebook account is refused
   ("too new to create a business account") for about an hour.
2. *Use cases › Customize › Step 1. Try it out* shows the test number, its
   **Phone number ID**, the **Messaging account ID** (the WhatsApp Business
   Account) and *Generate token*. Under *Recipient*, add your own phone (up
   to five) and send the sample message once. The Graph API version is in
   the sample `curl`.
3. *App settings › Basic*: copy the **App secret**.
4. In `.env`:
   ```
   WHATSAPP_TRANSPORT=meta
   WHATSAPP_API_VERSION=v25.0
   WHATSAPP_ACCESS_TOKEN=...
   WHATSAPP_APP_SECRET=...
   WHATSAPP_VERIFY_TOKEN=<any random string>
   PIOLET_PHONE_NUMBER_ID=<Phone number ID>   # or DOCTOR_PHONE_NUMBER_ID for exercise 2
   DOCTOR_PHONE_NUMBER_ID=
   ```
   A number serves one assistant. With a single test number, demo one
   exercise, switch the variable and restart, or register a second number.
5. Check the settings and link the app to the WhatsApp account:
   `uv run python scripts/check_whatsapp.py --waba <Messaging account ID> --subscribe`.
   Meta had linked the account only to its own dashboard app, so no message
   from the phone reached the webhook until this was done.
6. Start the server and expose it:
   `uv run uvicorn --factory app.main:app_factory --port 8000` and
   `cloudflared tunnel --url http://localhost:8000` (or `ngrok http 8000`).
7. *Step 2. Production setup › Configure Webhooks*: callback URL
   `https://<tunnel>/webhook`, the verify token from step 4, *Verify and
   save*, then subscribe to the **messages** field. *Test* on that row sends
   a signed sample event; the service accepts it and ignores it, because
   its business number is a dummy.
8. Exercise 2: put your own number on one entry in
   `config/prescriptions.yaml`, with the patient name that appears in the lab
   result you will send.
9. Message the test number from your phone. If the phone offers only
   "Invite to WhatsApp", reply in the chat opened by the sample message from
   step 2 instead.

If replies stop with `(#131005) Access denied` while the token is valid, run
`check_whatsapp.py`: it prints Meta's reason for blocking the account
(business profile without legal name, country and website; no payment
method; no business verification) and the fix Meta suggests.

The access token from the API Setup page expires after 24 hours; for anything
longer, create a System User token in Business Manager.

## Commands actually run, and their results

All run on Windows 11 with Python 3.12, Docker 29, Terraform 1.17 and Ollama
`qwen2.5:7b` on an RTX 5050 laptop.

### On this version (after the review fixes)

| Command | Result |
|---|---|
| `uv run ruff check .` · `uv run ruff format --check .` | clean |
| `uv run mypy app` (strict) | no issues, 39 files |
| `uv run pytest --cov=app` | 140 passed, 89.5% coverage |
| The delivery, conversation, PIOLET, doctor and order tests on **Postgres 17** (SQLite fixtures swapped for a Postgres URL) | 58 passed |
| Two `SenderLocks` on separate engines against Postgres 17 (two instances) | same sender: second try-lock refused, blocking waiter runs only after release; other sender: not blocked |
| `alembic upgrade head` · `check` · `downgrade base` · `upgrade head`, on SQLite and on Postgres 17 | applied (0001 → 0002), no drift, reversible |
| `uv run python scripts/eval_agent.py --runs 3` (real LLM, real speech-to-text) | **39/39**: the 9 earlier cases, plus "the compact one" after an area (5 boards, €44.50), a plain "Yes" confirming, "thanks" after a quote confirming nothing, "a large quantity of standard boards" |
| `scripts/simulate.py` against the running server (console transport): brief scenario; "5 standard boards" then "Yes" | €27.60 → "Quote 2 • Replaces quote 1 … €74.00" → "Your order is confirmed!"; "Yes" → "Your order is confirmed!" |
| `scripts/simulate.py --doctor`: right patient, same result again, someone else's result, unknown number | prescription sent once · "already sent" · held · held |
| `docker build .` then the CI smoke test (`docker run` + `GET /health`, recovery sweep on) | 200, no errors from the sweep |
| Trivy on the image (`--severity HIGH,CRITICAL --ignore-unfixed`) | nothing found |
| `pip-audit` on the exported locked runtime dependencies | no known vulnerabilities |
| `terraform fmt -check` · `validate` · `terraform test` (mocked provider) | valid; 4 test runs passed, including a plan refused for exceeding the database's connections |
| 6 conversations at once, slow LLM, a pool of 4 connections, Postgres 17 | without the concurrency cap: `QueuePool limit … timed out`, messages failed or stuck; with it: all 6 answered, in turn |
| `actionlint` on `.github/workflows/ci.yml` | clean, including shellcheck |

### On the previous version

Not re-run since the review fixes. The fixes touch the code behind these
rows: the confirmation rules, the outbox and the Terraform layout.

| Command | Result |
|---|---|
| `docker compose up --build` then the simulator against it | both exercises work on Postgres 17; first voice note answered in 6.6 s |
| `gitleaks dir` on every committed folder | no leaks |
| The CI workflow on GitHub, triggered by the first push to `main` | all six checks and the image build (with its smoke test) passed; deploy skipped because no GCP project is configured. See the repository's *Actions* tab. |
| **Real WhatsApp, exercise 1:** Meta test number, server on this laptop behind `cloudflared`, messages typed on a real phone | "I need seven square metres of standard boards" → Quote 1, 3 × STD, €27.60 → "No, actually, five large-format moisture-resistant boards" → "Quote 2 • Replaces quote 1. … 5 pieces at €14.80 each. Total to pay: €74.00. To order, write or say "I confirm quote 2." …" → "I confirm quote 2" → "Your order is confirmed!" with reservation number |
| **Real WhatsApp, voice note** from the same phone | downloaded from Meta, transcribed as "No, actually 5 large format moisture resistant boards.", correct quote built. The reply was refused by Meta (see below), not by the service |
| Real WhatsApp webhook checks | Meta's subscription check answered; Meta's signed test event accepted; an unsigned POST got 401 and a wrong verify token 403 through the public tunnel |
| `scripts/check_whatsapp.py --waba <id>` | token, Phone number ID, sending status and app subscription read back from Meta |

Sample data: the lab results and prescriptions in [samples/](samples/) are
**dummy PDFs** with fictitious patients, generated by
[scripts/make_sample_pdfs.py](scripts/make_sample_pdfs.py), used in place of
the test's sample files as agreed with the team. The voice notes in [samples/voice/](samples/voice/) were made with
Windows text-to-speech.

## Steps proposed but not run

* **The Twilio Sandbox from a real phone.** The Twilio transport is covered by
  11 automated tests (signature checked against Twilio's own library,
  parsing, the doctor flow end to end, signed document links, the requests
  sent to Twilio's API). Against a real Twilio trial account, the
  credentials check passed (`check_whatsapp.py`), the server answered through
  the public tunnel and rejected unsigned requests, and the phone joined the
  new Console's guided trial. The webhook could not be pointed at the service
  because that account had no access to the legacy Console's Sandbox
  settings (see the Twilio steps above), so no message went through Twilio
  end to end.
* **Exercise 2 on real WhatsApp.** Tested with the simulator, locally and in
  Docker, but not from a phone. It runs on the same WhatsApp layer as
  exercise 1, which was tested on real WhatsApp (above); the Twilio steps
  above cover it.
* **Voice-note reply on real WhatsApp.** After the text scenario had
  completed, Meta started refusing every send from the new business account
  with `(#131005) Access denied`. Meta's own account status
  (`check_whatsapp.py`) gave the reason: no payment method on the WhatsApp
  account, and the business not yet verified. This is an account setting on
  Meta's side, not a code change; adding a payment method in WhatsApp Manager
  is the next step. The service did the right thing: it logged the refusal
  as a permanent error, marked the reply as failed and did not retry in a
  loop.
* **`terraform plan` / `apply` against a real project** and the **deploy
  job**: need a GCP project. `terraform test` applies the configuration to a
  mocked provider only, which checks the wiring but not Google's API-side
  rules. The Workload Identity Federation pool and deploy account are now in
  [infra/main.tf](infra/main.tf); `terraform output
  github_repository_variables` gives the repository variables the deploy job
  needs. Until `GCP_PROJECT_ID` is set, the deploy job is skipped and
  everything else runs.
* **The no-traffic deploy job on GitHub**: skipped until a GCP project is
  configured. The other new CI jobs (dependency audit, `terraform test`,
  coverage gate, Trivy) passed on GitHub's runners on pull request #1.

## Deploying to Google Cloud (proposed)

[infra/main.tf](infra/main.tf) deploys the same image as **two separate
services**, `whatsapp-agents-piolet` and `whatsapp-agents-doctor`, so the
sales bot (which calls an LLM) and the medical-data service share no
identity, secret, database or bucket. Per assistant:
* a Cloud Run service with its own service account, 1 to `max_instances`
  instances (1 by default). Per-sender ordering is a Postgres lock, so more
  instances are safe; the limit is database connections: every instance
  may open `db_connections_per_instance` (10), and Terraform refuses a plan
  where services x instances x that exceeds the tier's `max_connections`
  (25 on the demo `db-f1-micro`) minus 5. Raise `db_tier` and
  `db_max_connections` to allow more instances;
* Secret Manager secrets that only that account can read (the doctor's
  service gets no LLM key);
* its own database on a shared Cloud SQL Postgres instance, reached through
  the Cloud SQL connector (public address with no authorised networks: only
  IAM-authorised connector traffic gets in);
* a Cloud Run job for its migrations.

The doctor's service also gets a versioned bucket for `prescriptions.yaml`
and the PDFs, mounted **read-only**, and a separate lab-results bucket with a
retention rule. Shared: an Artifact Registry repository, and a deploy service
account that GitHub Actions impersonates through Workload Identity Federation,
limited to this repository's `main` branch. The LLM endpoint and monitoring
are described in comments in that file.

**Health data.** For a real practice in France, the doctor's part must be
hosted under an HDS (health-data hosting) contract: apply the file in a
separate project created under that contract with `-var 'assistants=["doctor"]'`,
and the PIOLET part elsewhere with `-var 'assistants=["piolet"]'`.

```bash
cd infra
terraform init
terraform apply -var project_id=<project> -var github_repository=<owner>/<repo> \
  -var image=<region>-docker.pkg.dev/<project>/apps/whatsapp-agents:<sha> \
  -var llm_base_url=<url> -var llm_model=<model> \
  -var piolet_phone_number_id=<id> -var doctor_phone_number_id=<id>
# one value per secret, e.g.:
gcloud secrets versions add whatsapp-agents-piolet-database-url --data-file=-
gcloud run jobs execute whatsapp-agents-piolet-migrate --region <region> --wait
terraform output github_repository_variables   # -> repository variables for CI
```

Then set each `terraform output webhook_urls` entry as the callback URL of
the matching number in the Meta app.

## CI/CD

[.github/workflows/ci.yml](.github/workflows/ci.yml):

| Event | What runs |
|---|---|
| Pull request to `main` | all checks, image build and scan |
| Push to `main` | all checks, then image, then deploy (if GCP is configured) |
| Manual (`workflow_dispatch`) | all checks; deploy only on `main` |

```
lint ─────────────┐
typecheck ────────┤
test ─────────────┤
migrations-pg ────┼──> image ──> deploy
dependency-audit ─┤
secret-scan ──────┤
terraform ────────┘
```

* **lint:** `ruff check`, `ruff format --check`
* **typecheck:** `mypy app`
* **test:** `pytest` with coverage; below 85% fails. The LLM is scripted, so no model or key is needed.
* **migrations-pg:** on a Postgres 17 service, `upgrade head`, `check`, `downgrade base`, `upgrade head`.
* **dependency-audit:** `pip-audit` over the exact locked runtime dependencies.
* **secret-scan:** gitleaks over every commit.
* **terraform:** `fmt -check`, `init -backend=false`, `validate`, and `terraform test`, which applies the configuration to a mocked provider and checks the isolation rules (own identity per service, secrets readable by their own service only, no LLM key for the doctor, prescriptions read-only, lab-result retention).
* **image:** build, a smoke test that starts the container and expects `GET /health` to return 200, then a Trivy scan that fails on a HIGH or CRITICAL vulnerability with a fix available.
* **deploy:** authenticates through Workload Identity Federation (no stored key), pushes to Artifact Registry, runs each assistant's migration job and stops if one fails, deploys each new revision **with no traffic**, smoke-tests that revision's own URL (`/health`, and `/version` must report the commit), and only then moves traffic to it. It runs in the `production` environment, so required reviewers can gate it. Terraform ignores the image and traffic of the services (`lifecycle`), so a later `terraform apply` does not roll back a deploy.

Every third-party action is pinned to a commit SHA.

**Stop conditions:**
* Any check failing blocks the image job, and with it the deploy.
* A vulnerable image (HIGH/CRITICAL, fix available) is not deployed.
* A failed migration stops the deploy before any revision changes.
* A failed smoke test stops the deploy while the new revision has no traffic: customers stay on the previous one.
* A newer push to a branch cancels the older run; runs on `main` queue instead.

## Known limits and next steps

* **Concurrent conversations per instance.** A conversation in progress holds
  up to two database connections on Postgres: its sender lock, held while the
  LLM thinks, and a short unit of work. Each instance therefore runs
  `(DB_POOL_SIZE + DB_MAX_OVERFLOW - 2) / 2` conversations at once (9 with
  the defaults of 10 + 10; 4 with the 10 connections set on Cloud Run) and
  queues the rest, so a burst slows replies instead of failing them. More
  throughput means more instances and a bigger database tier. A lock that
  does not hold a connection (a lease row with an expiry) would remove the
  first of the two connections.

* **Settings are edited by whoever runs the service, not by the doctor.**
  The prescriptions are a YAML file plus PDFs in a bucket, and the doctor's
  number is Meta's phone-number ID in the deployment. That meets "without
  touching the source code", but a practice would want a small admin page
  (upload a PDF, pick the patient, approve) writing the same registry.
* **Sends with an unknown outcome** (`unknown` rows, `delivery_unknown` lab
  results) need a person: the service never guesses. Meta's delivery-status
  webhooks (`statuses`) could settle most of them automatically.
* **Lab results that are scans** have no text to check the name against, so
  they are held. The practice can allow sending anyway, per registry, when the
  number has exactly one approved prescription
  (`require_name_in_lab_result: false`), or OCR can be added.
* **WhatsApp's 24-hour window.** Replies are always within 24 hours of the
  customer's message, so plain messages are allowed. A message started by the
  business would need an approved template.
* **Sender numbers in some countries.** In a few countries (for example Brazil
  and Mexico) the WhatsApp sender ID can differ from the number as usually
  written. Registry numbers there should be entered as WhatsApp reports them.
* **CUDA on the dev machine.** faster-whisper falls back to CPU when the CUDA
  runtime libraries are missing (2–6 s per voice note on CPU).
