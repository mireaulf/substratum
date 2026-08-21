#!/usr/bin/env bash
# Build once, deploy twice: a public board and a private worker.
#
# OAuth clients are NOT required on the first run. You cannot create them until
# you know the web service's URL, and that URL does not exist until this script
# has run. So: deploy, read the URLs it prints, create the two clients, then
# run infra/set-oauth.sh.
set -euo pipefail

PROJECT="${SUBSTRATUM_GCP_PROJECT:?set SUBSTRATUM_GCP_PROJECT}"
REGION="${SUBSTRATUM_GCP_LOCATION:-northamerica-northeast1}"
ADMINS="${SUBSTRATUM_BOOTSTRAP_ADMINS:?set SUBSTRATUM_BOOTSTRAP_ADMINS to your email}"

say() { printf '\n\033[1m==> %s\033[0m\n' "$1"; }
die() { printf '\033[31merror: %s\033[0m\n' "$1" >&2; exit 1; }

say "Preflight"
command -v gcloud >/dev/null || die "gcloud is not installed"
gcloud auth list --filter=status:ACTIVE --format='value(account)' | grep -q . \
  || die "not logged in -- run: gcloud auth login"
git rev-parse --short HEAD >/dev/null 2>&1 || die "not a git checkout (needed to tag the image)"
gcloud config set project "$PROJECT" >/dev/null

# Fail before building rather than halfway through creating resources.
for secret in substratum-token-key substratum-session-secret \
              substratum-anthropic-key substratum-database-url; do
  gcloud secrets describe "$secret" >/dev/null 2>&1 \
    || die "secret '$secret' is missing -- run infra/setup.sh first"
done
for sa in substratum-runner substratum-invoker; do
  gcloud iam service-accounts describe "${sa}@${PROJECT}.iam.gserviceaccount.com" \
    >/dev/null 2>&1 || die "service account '$sa' is missing -- run infra/setup.sh first"
done
echo "ok"

IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/substratum/app:$(git rev-parse --short HEAD)"
RUNNER="substratum-runner@${PROJECT}.iam.gserviceaccount.com"
INVOKER="substratum-invoker@${PROJECT}.iam.gserviceaccount.com"
TOPIC="projects/${PROJECT}/topics/substratum-gmail"

gcloud artifacts repositories create substratum --repository-format=docker \
  --location="$REGION" 2>/dev/null || true

say "Building $IMAGE"
gcloud builds submit --tag "$IMAGE" .

# Everything sensitive comes from Secret Manager; only non-secret configuration
# is passed as environment variables.
SECRETS="SUBSTRATUM_TOKEN_ENCRYPTION_KEY=substratum-token-key:latest"
SECRETS="${SECRETS},SUBSTRATUM_SESSION_SECRET=substratum-session-secret:latest"
SECRETS="${SECRETS},ANTHROPIC_API_KEY=substratum-anthropic-key:latest"
SECRETS="${SECRETS},SUBSTRATUM_DATABASE_URL=substratum-database-url:latest"

# `^@^` switches the delimiter to @, so values containing commas (a Neon URL
# with several query parameters, an allowlist of addresses) survive intact.
ENV="^@^SUBSTRATUM_ENVIRONMENT=production"
ENV="${ENV}@SUBSTRATUM_GCP_PROJECT=${PROJECT}"
ENV="${ENV}@SUBSTRATUM_GCP_LOCATION=${REGION}"
ENV="${ENV}@SUBSTRATUM_PUBSUB_TOPIC=${TOPIC}"
ENV="${ENV}@SUBSTRATUM_TASKS_QUEUE=substratum-classify"
ENV="${ENV}@SUBSTRATUM_TASKS_SERVICE_ACCOUNT=${INVOKER}"
ENV="${ENV}@SUBSTRATUM_PUBSUB_PUSH_SERVICE_ACCOUNT=${INVOKER}"
ENV="${ENV}@SUBSTRATUM_BOOTSTRAP_ADMINS=${ADMINS}"

# --set-env-vars and --set-secrets REPLACE the whole set, so a redeploy would
# otherwise wipe whatever set-oauth.sh attached and silently break sign-in.
# Carry the existing OAuth configuration forward if it is already there.
existing_env() {
  gcloud run services describe "$1" --region "$REGION" \
    --format="value(spec.template.spec.containers[0].env.filter(\"name:$2\").extract(value))" \
    2>/dev/null | head -1
}
PRIOR_SIGNIN_ID="${SUBSTRATUM_SIGNIN_CLIENT_ID:-$(existing_env substratum-web SUBSTRATUM_SIGNIN_CLIENT_ID)}"
PRIOR_GMAIL_ID="${SUBSTRATUM_GMAIL_CLIENT_ID:-$(existing_env substratum-web SUBSTRATUM_GMAIL_CLIENT_ID)}"

if [ -n "$PRIOR_SIGNIN_ID" ]; then
  ENV="${ENV}@SUBSTRATUM_SIGNIN_CLIENT_ID=${PRIOR_SIGNIN_ID}"
  SECRETS="${SECRETS},SUBSTRATUM_SIGNIN_CLIENT_SECRET=substratum-signin-secret:latest"
  echo "carrying forward existing sign-in client"
fi
if [ -n "$PRIOR_GMAIL_ID" ]; then
  ENV="${ENV}@SUBSTRATUM_GMAIL_CLIENT_ID=${PRIOR_GMAIL_ID}"
  SECRETS="${SECRETS},SUBSTRATUM_GMAIL_CLIENT_SECRET=substratum-gmail-secret:latest"
  echo "carrying forward existing gmail client"
fi

# Worker first: the web service needs its URL, and Pub/Sub needs it to exist.
say "Deploying worker (private)"
gcloud run deploy substratum-worker \
  --image "$IMAGE" --region "$REGION" \
  --service-account "$RUNNER" \
  --no-allow-unauthenticated \
  --set-env-vars "${ENV}@SUBSTRATUM_SERVICE=worker" \
  --set-secrets "$SECRETS" \
  --min-instances=0 --max-instances=5 --quiet

WORKER_URL=$(gcloud run services describe substratum-worker --region "$REGION" \
  --format='value(status.url)')

# Re-deploy with its own URL: the OIDC audience check needs to know it, and it
# cannot be known before the service exists.
gcloud run services update substratum-worker --region "$REGION" \
  --update-env-vars "SUBSTRATUM_WORKER_BASE_URL=${WORKER_URL}" --quiet >/dev/null

say "Deploying web (public)"
gcloud run deploy substratum-web \
  --image "$IMAGE" --region "$REGION" \
  --service-account "$RUNNER" \
  --allow-unauthenticated \
  --set-env-vars "${ENV}@SUBSTRATUM_SERVICE=web@SUBSTRATUM_WORKER_BASE_URL=${WORKER_URL}" \
  --set-secrets "$SECRETS" \
  --min-instances=0 --max-instances=3 --quiet

WEB_URL=$(gcloud run services describe substratum-web --region "$REGION" \
  --format='value(status.url)')
gcloud run services update substratum-web --region "$REGION" \
  --update-env-vars "SUBSTRATUM_PUBLIC_BASE_URL=${WEB_URL}" --quiet >/dev/null

say "Letting the invoker call the worker"
gcloud run services add-iam-policy-binding substratum-worker --region "$REGION" \
  --member="serviceAccount:${INVOKER}" --role="roles/run.invoker" --quiet >/dev/null

say "Pub/Sub push subscription"
gcloud pubsub subscriptions create substratum-gmail-push \
  --topic=substratum-gmail \
  --push-endpoint="${WORKER_URL}/pubsub/gmail" \
  --push-auth-service-account="$INVOKER" \
  --ack-deadline=60 2>/dev/null \
|| gcloud pubsub subscriptions update substratum-gmail-push \
  --push-endpoint="${WORKER_URL}/pubsub/gmail" \
  --push-auth-service-account="$INVOKER" >/dev/null

say "Hourly watch renewal (Gmail expires a watch after 7 days)"
gcloud scheduler jobs create http substratum-renew-watch \
  --location="$REGION" --schedule="17 * * * *" \
  --uri="${WORKER_URL}/tasks/renew-watch" --http-method=POST \
  --oidc-service-account-email="$INVOKER" --oidc-token-audience="$WORKER_URL" 2>/dev/null \
|| gcloud scheduler jobs update http substratum-renew-watch \
  --location="$REGION" --schedule="17 * * * *" \
  --uri="${WORKER_URL}/tasks/renew-watch" \
  --oidc-service-account-email="$INVOKER" --oidc-token-audience="$WORKER_URL" >/dev/null

cat <<DONE

$(say "Deployed")
Web:    ${WEB_URL}
Worker: ${WORKER_URL}  (private)

Remaining steps, in order:

1. Migrate the database, from a checkout with the dev deps installed:

     SUBSTRATUM_DATABASE_URL='<your neon pooled url>' alembic upgrade head

2. Create TWO OAuth clients (type: Web application) at
   https://console.cloud.google.com/apis/credentials?project=${PROJECT}

     Sign-in client   authorised redirect URI:
       ${WEB_URL}/auth/callback

     Gmail client     authorised redirect URI:
       ${WEB_URL}/auth/gmail/callback

3. Hand them to the web service:

     SUBSTRATUM_GCP_PROJECT=${PROJECT} \\
     SUBSTRATUM_SIGNIN_CLIENT_ID=... SUBSTRATUM_SIGNIN_CLIENT_SECRET=... \\
     SUBSTRATUM_GMAIL_CLIENT_ID=... SUBSTRATUM_GMAIL_CLIENT_SECRET=... \\
     ./infra/set-oauth.sh

4. Confirm the consent screen is PUBLISHED ("In production"). Left in Testing,
   refresh tokens expire after 7 days and you reconnect Gmail every week.

5. Open ${WEB_URL}, sign in, connect Gmail, click through the
   "Google hasn't verified this app" warning once.
DONE
