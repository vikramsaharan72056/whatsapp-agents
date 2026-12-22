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
| Tests (76) | [tests/](tests/) |
| LLM evaluation against the real model | [scripts/eval_agent.py](scripts/eval_agent.py) |
| WhatsApp simulator, demo reset, lab-result review, Meta setup check | [scripts/](scripts/) |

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
   processed one at a time, in order. Slow work (media download, transcription)
   runs outside the database transaction. The decision and the outgoing
   message rows are then saved in **one** transaction. A retry after a crash
   resumes at the first unfinished step: it never creates a second quote or
   sends a second prescription.
3. **Outbox.** Each reply has a unique idempotency key and is sent at most
   once. Failures are recorded on the row with their error type.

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
  order is never left to a model's interpretation.
* **Stock** is reserved atomically on confirmation: a conditional
  `UPDATE … WHERE stock >= n` per line inside a savepoint, all or nothing. One
  reservation per quote is enforced by a unique key.
* **Quote versions.** A new request supersedes the open quote ("Quote 2 •
  Replaces quote 1"). Confirming a superseded or cancelled quote is refused,
  with the reason.

Guardrails added after testing with the real 7B model
([app/piolet/agent.py](app/piolet/agent.py)), each covered by a test:

| Observed with qwen2.5:7b | Guardrail |
|---|---|
| "five boards" sent as `area_m2=15` | When the customer gave a number but no area unit, an area is rejected and the model is told to use `pieces` |
| Model shortened "large-format moisture-resistant" and then asked which one | Search returns an explicit `match` / `ambiguous` decision; ties are broken with the customer's own words |
| Asked to reduce the quantity without saying how many were left | A stock shortage ends the turn with a message written by code from the real figures |
| Wrote an imitation quote in plain text ("Total to pay: Calculated for you.") | Plain answers that look like a quote are sent back once, then replaced by a safe reply; past quotes appear in the history only as a one-line note |

Ambiguity is handled by asking: "moisture-resistant boards" matches both
large-format (HYD) and compact (MINI), so the assistant asks which one.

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
   sent on <date>".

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
folder live in a Cloud Storage bucket mounted into the service.

### Production concerns

* **Personal data.** Logs are JSON with an allow-list of fields; phone numbers
  are masked to the last four digits; message bodies, transcripts and file
  contents are never logged. Sentry (optional) collects no personal data at the
  source and a `before_send` scrub removes what remains; the contract is locked
  by [tests/test_sentry_scrub.py](tests/test_sentry_scrub.py).
* **Errors.** Outbound calls raise `TransientError` (timeouts, 429, 5xx,
  retried with exponential backoff and jitter) or `PermanentError` (never
  retried). An unexpected failure is reported, recorded on the message, and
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

* **Ollama** (free, local, no key): `ollama pull qwen2.5:7b`. This is the default
  in `.env.example`.
* **OpenAI** (API key): in `.env` set `LLM_BASE_URL=https://api.openai.com/v1`,
  `LLM_MODEL=gpt-4o-mini` and `LLM_API_KEY=sk-...`. No code change; the agent
  only uses standard chat completions with tool calls.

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

## Commands actually run, and their results

All run on Windows 11 with Python 3.12, Docker 29, Terraform 1.17 and Ollama
`qwen2.5:7b` on an RTX 5050 laptop.

| Command | Result |
|---|---|
| `uv run ruff check .` · `uv run ruff format --check .` | clean |
| `uv run mypy app` (strict) | no issues, 37 files |
| `uv run pytest` | 76 passed (11 of them for the Twilio transport) |
| `uv run python scripts/eval_agent.py --runs 3` (real LLM, real speech-to-text) | **27/27**: brief scenario, brief as voice notes, paraphrase, French, pieces vs m², ambiguity then clarification, stock limit, change then cancel |
| `scripts/simulate.py` against the running server: PIOLET scenario as text and as voice notes | €27.60 → "Quote 2 • Replaces quote 1 … €74.00" → "Your order is confirmed!" |
| `scripts/simulate.py --doctor`: right patient, same result again, someone else's result, unknown number | prescription sent once · "already sent" · held · held |
| `docker build .` | image builds (623 MB compressed), runs as non-root |
| `docker compose up --build` then the simulator against it | both exercises work on Postgres 17; first voice note answered in 6.6 s |
| `alembic upgrade head` · `alembic check` · `alembic downgrade base` · `alembic upgrade head` (Postgres 17) | applied, no drift, reversible |
| CI image smoke test (`docker run` + `GET /health`) | 200 |
| `terraform fmt -check` · `terraform init -backend=false` · `terraform validate` | valid against the Google provider 6.x schema |
| `actionlint` on `.github/workflows/ci.yml` | clean, including shellcheck |
| `gitleaks dir` on every committed folder | no leaks |
| The CI workflow on GitHub, triggered by the first push to `main` | all six checks and the image build (with its smoke test) passed; deploy skipped because no GCP project is configured. See the repository's *Actions* tab. |
| **Real WhatsApp, exercise 1:** Meta test number, server on this laptop behind `cloudflared`, messages typed on a real phone | "I need seven square metres of standard boards" → Quote 1, 3 × STD, €27.60 → "No, actually, five large-format moisture-resistant boards" → "Quote 2 • Replaces quote 1. … 5 pieces at €14.80 each. Total to pay: €74.00. To order, write or say "I confirm quote 2." …" → "I confirm quote 2" → "Your order is confirmed!" with reservation number |
| **Real WhatsApp, voice note** from the same phone | downloaded from Meta, transcribed as "No, actually 5 large format moisture resistant boards.", correct quote built. The reply was refused by Meta (see below), not by the service |
| Real WhatsApp webhook checks | Meta's subscription check answered; Meta's signed test event accepted; an unsigned POST got 401 and a wrong verify token 403 through the public tunnel |
| `scripts/check_whatsapp.py --waba <id>` | token, Phone number ID, sending status and app subscription read back from Meta |

Sample data: the lab results and prescriptions in [samples/](samples/) are
**fictitious**, generated by [scripts/make_sample_pdfs.py](scripts/make_sample_pdfs.py),
because the samples supplied with the test were not available when this was
built. The voice notes in [samples/voice/](samples/voice/) were made with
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
  settings (see the Twilio steps below), so no message went through Twilio
  end to end.
* **Exercise 2 on real WhatsApp.** Tested with the simulator, locally and in
  Docker, but not from a phone. It runs on the same WhatsApp layer as
  exercise 1, which was tested on real WhatsApp (above); the steps are below.
* **Voice-note reply on real WhatsApp.** After the text scenario had
  completed, Meta started refusing every send from the new business account
  with `(#131005) Access denied`. Meta's own account status
  (`check_whatsapp.py`) gave the reason: no payment method on the WhatsApp
  account, and the business not yet verified. This is an account setting on
  Meta's side, not a code change; adding a payment method in WhatsApp Manager
  is the next step. The service did the right thing: it logged the refusal
  as a permanent error, marked the reply as failed and did not retry in a
  loop.
* **`terraform plan` / `apply`** and the **deploy job**: need a GCP project,
  a Workload Identity Federation provider, and the repository variables
  `GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WIF_PROVIDER` and
  `GCP_DEPLOY_SERVICE_ACCOUNT`. Until `GCP_PROJECT_ID` is set, the deploy job
  is skipped and everything else runs.

### Connecting WhatsApp through the free Twilio Sandbox

The quickest way to put both exercises on real WhatsApp: a free Twilio trial
account, no Meta business account, no business verification, no payment
method. The Sandbox is a shared Twilio number that each tester joins once.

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
4. Start the server and a tunnel (as for Meta, step 6 below). In `.env`:
   ```
   WHATSAPP_TRANSPORT=twilio
   TWILIO_ACCOUNT_SID=AC...
   TWILIO_AUTH_TOKEN=...
   PUBLIC_BASE_URL=https://<tunnel>
   PIOLET_PHONE_NUMBER_ID=+14155238886   # the Sandbox number shown in step 2; or DOCTOR_PHONE_NUMBER_ID
   DOCTOR_PHONE_NUMBER_ID=
   ```
   `uv run python scripts/check_whatsapp.py` checks the credentials and
   prints the webhook URL.
5. Same legacy page, *Sandbox settings › Sandbox configuration*:
   **When a message comes in** = `https://<tunnel>/twilio/webhook`, method
   **POST**. Save.
6. Message the Sandbox number from the phone that joined.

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

### Connecting real WhatsApp numbers (Meta Cloud API)

These are the steps that were followed for the real-WhatsApp test above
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

## Deploying to Google Cloud (proposed)

[infra/main.tf](infra/main.tf) creates:
* a Cloud Run service with its own service account;
* Secret Manager secrets that only that account can read;
* Cloud SQL Postgres, reached through the Cloud SQL socket;
* a versioned Cloud Storage bucket mounted at `/practice` for the doctor's files;
* a Cloud Run job for migrations;
* public invoke access for the webhook (requests are authenticated by the app's signature check).

The LLM endpoint and monitoring are described in comments in that file.

```bash
cd infra
terraform init
terraform apply -var project_id=<project> -var image=<region>-docker.pkg.dev/<project>/apps/whatsapp-agents:<sha> \
  -var llm_base_url=<url> -var llm_model=<model> -var piolet_phone_number_id=<id>
gcloud secrets versions add whatsapp-agents-whatsapp-access-token --data-file=-   # and the other four secrets
gcloud run jobs execute whatsapp-agents-migrate --region <region> --wait
```

Then set `terraform output webhook_url` as the callback URL in the Meta app.

## CI/CD

[.github/workflows/ci.yml](.github/workflows/ci.yml):

| Event | What runs |
|---|---|
| Pull request to `main` | all checks |
| Push to `main` | all checks, then image, then deploy (if GCP is configured) |
| Manual (`workflow_dispatch`) | all checks; deploy only on `main` |

```
lint ─────────────┐
typecheck ────────┤
test ─────────────┤
migrations-pg ────┼──> image ──> deploy
secret-scan ──────┤
terraform ────────┘
```

* **lint:** `ruff check`, `ruff format --check`
* **typecheck:** `mypy app`
* **test:** `pytest`. The LLM is scripted, so no model or key is needed.
* **migrations-pg:** on a Postgres 17 service, `upgrade head`, `check`, `downgrade base`, `upgrade head`.
* **secret-scan:** gitleaks over every commit.
* **terraform:** `fmt -check`, `init -backend=false`, `validate`.
* **image:** build, then a smoke test that starts the container and expects `GET /health` to return 200.
* **deploy:** authenticates through Workload Identity Federation (no stored key), pushes to Artifact Registry, runs the migration job and stops if it fails, deploys the revision, then smoke-tests `/health` and checks that `/version` reports the deployed commit. It runs in the `production` environment, so required reviewers can gate it.

**Stop conditions:**
* Any check failing blocks the image job, and with it the deploy.
* A failed migration stops the deploy before traffic moves.
* A failed smoke test fails the run.
* A newer push to a branch cancels the older run; runs on `main` queue instead.

## Known limits and next steps

* **One instance.** Per-sender ordering uses an in-process lock, so Cloud Run
  is capped at one instance. To scale out, move the lock to Postgres
  (`pg_advisory_xact_lock` on the sender) or hand messages to Cloud Tasks with
  one queue per sender.
* **Failed sends are not retried automatically.** They stay `failed` in
  `outbound_message` with their error type. A scheduled job re-sending them by
  their idempotency key is the next step.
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
