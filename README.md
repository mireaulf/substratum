# Substratum

Turns inbound email into classified, scheduled action items, and shows what is
coming up **by day and by topic**.

Every message arriving in the inbox is classified with a **due date** and one or
more **topics**. Newsletters are detected before any model call and rolled up
into a single persistent thread per sender, so recurring mail never buries real
work. Gmail access is **read-only** — the only scope requested is
`gmail.readonly`, so the credentials are incapable of modifying the mailbox.

```
Gmail ──▶ Pub/Sub ──push──▶ worker ──▶ Cloud Tasks ──▶ classify ──▶ Postgres ──▶ board
```

## How it works

**Live, not polled.** Gmail's `users.watch` publishes to a Pub/Sub topic, which
pushes to the worker. A notification carries only `{emailAddress, historyId}`,
so the worker diffs against its stored cursor to find what actually arrived.

**Classification runs in Cloud Tasks, not inline.** One task per message. That
buys per-message retry with backoff, a queue-level concurrency cap protecting
the Anthropic rate limit, and a fast Pub/Sub ack — so a slow model call can
never stall the subscription.

**Newsletters never reach the model.** Detection is deterministic and free,
keyed off `List-Unsubscribe` / `List-Id` / `Precedence` rather than guesses
about subject wording. Bulk mail is the majority of inbox volume, so this is the
main cost control. Bulk-shaped mail whose subject reads as transactional — an
overdue bill, a failed payment, an expiring domain — is deliberately handed to
the classifier instead of being filed away.

**Two services, one image.** `substratum-web` is public. `substratum-worker` is
deployed `--no-allow-unauthenticated`, so Cloud Run IAM admits only the Pub/Sub
and Cloud Tasks service accounts; it independently verifies the OIDC token *and
which service account signed it*, so a misconfigured binding does not become an
open ingestion endpoint.

## Topics are yours to edit

`config/topics.yaml` is the single source of truth for the classifier's
vocabulary, its rubric, and the board's chips. Each `description` is what the
model reasons against, so being concrete — naming actual properties, employers,
vendors — buys far more accuracy than adding more topics.

```yaml
topics:
  - key: proprietes          # stored in the database; changing it orphans items
    label: Propriétés        # shown on the board; safe to change
    color: "#8b5cf6"
    description: >           # the classification rubric
      Rental and owned real estate: 10381 Chambord, 10370 Berri, Peribonka.
      Tenants, repairs, Hydro-Québec, municipal taxes, condo fees.
```

Prefer few sharp topics over many overlapping ones. After editing, run
`substratum reclassify` to re-run stored messages.

## Try it before deploying anything

Classification is testable with no Google Cloud, no database, and no
deployment:

```bash
uv venv && uv pip install -e ".[dev]"
export ANTHROPIC_API_KEY=...
substratum topics                              # what the classifier can choose
substratum classify-file some-email.eml        # what the board would show
substratum doctor                              # what is still unconfigured
```

Save a few real emails from Gmail (⋮ → *Download message*) and tune
`topics.yaml` against them first. It is much cheaper to get the vocabulary right
here than after 1,600 messages have been classified against it.

## Deploying

Three phases, in this order. The ordering is not arbitrary: an OAuth client
needs the web service's redirect URI, and that URL does not exist until after
the first deploy — so OAuth comes last, not first.

```bash
export SUBSTRATUM_GCP_PROJECT=your-project
export SUBSTRATUM_BOOTSTRAP_ADMINS=you@example.com

./infra/setup.sh                              # APIs, service accounts, topic, queue, secrets
                                              # (prompts for the Anthropic key and Neon URL)
./infra/deploy.sh                             # build, deploy both services, wire push + scheduler
                                              # prints the exact redirect URIs to paste

SUBSTRATUM_DATABASE_URL=... alembic upgrade head

# then create the two OAuth clients using the printed URIs, and:
SUBSTRATUM_SIGNIN_CLIENT_ID=... SUBSTRATUM_SIGNIN_CLIENT_SECRET=... \
SUBSTRATUM_GMAIL_CLIENT_ID=... SUBSTRATUM_GMAIL_CLIENT_SECRET=... \
  ./infra/set-oauth.sh
```

`deploy.sh` runs a preflight first and refuses to start if a secret or service
account is missing, so a misconfiguration fails before anything is built rather
than halfway through creating resources. Re-running it is safe: the OAuth
configuration is carried forward rather than replaced.

Secrets — the Anthropic key, the Neon URL (which embeds a password), the token
encryption key and both client secrets — live in Secret Manager, never in Cloud
Run environment variables.

`setup.sh` prints the things it cannot script. One matters more than the rest:

> **Publish the OAuth app to "In production".** An app left in *Testing*
> expires refresh tokens after **7 days**, meaning you would reconnect Gmail
> every week. Published-but-unverified shows a *"Google hasn't verified this
> app"* warning once — click through it. Personal-use apps under 100 users are
> permitted to, and no CASA security assessment applies. That exemption ends the
> moment you onboard an unrelated user; serving other people would require
> Google app verification plus an annual third-party CASA assessment.

The other manual steps: create a Neon project, converting its **pooled**
connection string from `postgresql://` to `postgresql+asyncpg://`; and create
**two** OAuth clients rather than one — sign-in and Gmail kept separate, so a
lapsed mailbox consent still lets you sign in and reach the reconnect button.

`setup.sh` also grants `gmail-api-push@system.gserviceaccount.com` the Pub/Sub
Publisher role on the topic. Omitting that is the classic failure: `watch`
appears to succeed and then silently never delivers.

## Pulling in older mail

Live ingestion only ever sees mail arriving after the watch is registered — so
connecting an account does *not* classify the messages already sitting in your
inbox. Older mail comes in only when you ask for it, through **Ingest older
mail** on the board or:

```bash
POST /api/ingest/backfill  {"query": "in:inbox after:2026/07/01",
                            "max_messages": 200, "dry_run": true}
```

`dry_run` returns the match count without fetching a body or spending a token.
`max_messages` is required and the job refuses rather than truncating — a
mistyped query could otherwise classify thousands of messages and bill for every
one. Messages already held are skipped before any work is created, so re-running
a wider window is cheap and always safe.

## Cost

Cloud Run scales to zero; Pub/Sub, Cloud Tasks and Scheduler sit in free tiers
at this volume; Neon has a free tier; Secret Manager is cents. Infrastructure is
a few dollars a month at most.

**The Anthropic calls dominate**, which is why the newsletter pre-filter and the
backfill cap are design elements rather than tuning knobs. `SUBSTRATUM_MODEL`
defaults to `claude-opus-5`; `claude-haiku-4-5` is roughly 5× cheaper on both
input and output if you would rather trade accuracy for cost. Compare them on
your own mail with `substratum classify-file` before deciding.

## Development

```bash
uv pip install -e ".[dev]"
pytest                                    # no live services needed
ruff check src/ tests/
alembic upgrade head
```

The suite runs against in-memory SQLite, so it needs no database server; the
Gmail and Anthropic clients are stubbed. Production is Postgres and the columns
use dialect variants to keep both honest.
