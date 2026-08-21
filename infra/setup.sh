#!/usr/bin/env bash
# One-time Google Cloud setup for Substratum.
#
# Safe to re-run: every step tolerates the resource already existing.
# You still have to do three things by hand in the Console, because they have
# no scriptable API -- the script tells you which and when.

set -euo pipefail

PROJECT="${SUBSTRATUM_GCP_PROJECT:?set SUBSTRATUM_GCP_PROJECT}"
REGION="${SUBSTRATUM_GCP_LOCATION:-northamerica-northeast1}"
TOPIC="substratum-gmail"
SUBSCRIPTION="substratum-gmail-push"
QUEUE="substratum-classify"
RUNNER_SA="substratum-runner"
INVOKER_SA="substratum-invoker"

say() { printf '\n\033[1m==> %s\033[0m\n' "$1"; }

gcloud config set project "$PROJECT" >/dev/null

say "Enabling APIs"
gcloud services enable \
  gmail.googleapis.com pubsub.googleapis.com cloudtasks.googleapis.com \
  cloudscheduler.googleapis.com secretmanager.googleapis.com \
  run.googleapis.com artifactregistry.googleapis.com \
  cloudbuild.googleapis.com iam.googleapis.com

say "Service accounts"
# runner: the identity the two Cloud Run services run AS.
# invoker: the identity Pub/Sub and Cloud Tasks use to CALL the worker.
for sa in "$RUNNER_SA" "$INVOKER_SA"; do
  gcloud iam service-accounts create "$sa" --display-name "substratum $sa" 2>/dev/null || true
done
RUNNER="${RUNNER_SA}@${PROJECT}.iam.gserviceaccount.com"
INVOKER="${INVOKER_SA}@${PROJECT}.iam.gserviceaccount.com"

say "Pub/Sub topic"
gcloud pubsub topics create "$TOPIC" 2>/dev/null || true

# THE step people miss. Without this binding Gmail's watch call fails, or
# succeeds and silently never delivers. It is not optional and not implied.
say "Granting Gmail permission to publish to the topic"
gcloud pubsub topics add-iam-policy-binding "$TOPIC" \
  --member="serviceAccount:gmail-api-push@system.gserviceaccount.com" \
  --role="roles/pubsub.publisher" >/dev/null

say "Cloud Tasks queue"
# Concurrency is capped deliberately: every task is a paid Anthropic call, and
# an unbounded backfill would burst straight into the rate limit.
gcloud tasks queues create "$QUEUE" --location="$REGION" 2>/dev/null || true
gcloud tasks queues update "$QUEUE" --location="$REGION" \
  --max-dispatches-per-second=5 \
  --max-concurrent-dispatches=10 \
  --max-attempts=5 \
  --min-backoff=10s --max-backoff=300s >/dev/null

say "Token encryption key"
if ! gcloud secrets describe substratum-token-key >/dev/null 2>&1; then
  python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
    | gcloud secrets create substratum-token-key --data-file=- >/dev/null
  echo "created"
else
  echo "already exists (left alone -- rotating it would orphan the stored token)"
fi
python3 -c "import secrets; print(secrets.token_urlsafe(48))" \
  | gcloud secrets create substratum-session-secret --data-file=- 2>/dev/null || true

say "Application secrets"
# The Anthropic key and the Neon URL (which embeds a password) belong in
# Secret Manager, not in Cloud Run environment variables where anyone with
# Console read access can see them.
put_secret() {
  local name="$1" prompt="$2" value="${3:-}"
  if gcloud secrets describe "$name" >/dev/null 2>&1; then
    echo "$name: exists (use 'gcloud secrets versions add $name --data-file=-' to change)"
    return
  fi
  if [ -z "$value" ]; then
    read -rsp "$prompt: " value; echo
  fi
  printf '%s' "$value" | gcloud secrets create "$name" --data-file=- >/dev/null
  echo "$name: created"
}

put_secret substratum-anthropic-key "Anthropic API key" "${ANTHROPIC_API_KEY:-}"
put_secret substratum-database-url \
  "Neon POOLED url (postgresql+asyncpg://...)" "${SUBSTRATUM_DATABASE_URL:-}"

for secret in substratum-token-key substratum-session-secret \
              substratum-anthropic-key substratum-database-url; do
  gcloud secrets add-iam-policy-binding "$secret" \
    --member="serviceAccount:${RUNNER}" \
    --role="roles/secretmanager.secretAccessor" >/dev/null
done

cat <<MANUAL

$(say "Now do these three by hand -- they have no API")

1. OAuth consent screen -> PUBLISH THE APP ("In production").
   https://console.cloud.google.com/apis/credentials/consent?project=${PROJECT}

   This is the step that matters most. An app left in "Testing" expires
   refresh tokens after 7 DAYS, so you would reconnect Gmail every week.
   Published-but-unverified shows a "Google hasn't verified this app" warning
   once -- click through it. Personal-use apps under 100 users are allowed to,
   and no CASA assessment applies.

2. Create TWO OAuth client IDs (Web application) at
   https://console.cloud.google.com/apis/credentials?project=${PROJECT}

     a) Sign-in    redirect: https://<web-url>/auth/callback
     b) Gmail      redirect: https://<web-url>/auth/gmail/callback

   Two clients, not one, so a lapsed mailbox consent still lets you sign in
   and reach the reconnect button.

3. Create a Neon project (https://neon.tech) and copy the POOLED connection
   string. Convert it for asyncpg:
     postgresql://...      ->  postgresql+asyncpg://...

Then: infra/deploy.sh
MANUAL
