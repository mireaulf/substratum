#!/usr/bin/env bash
# Build once, deploy twice: a public board and a private worker.
set -euo pipefail

PROJECT="${SUBSTRATUM_GCP_PROJECT:?set SUBSTRATUM_GCP_PROJECT}"
REGION="${SUBSTRATUM_GCP_LOCATION:-northamerica-northeast1}"
DATABASE_URL="${SUBSTRATUM_DATABASE_URL:?set SUBSTRATUM_DATABASE_URL (Neon, pooled, +asyncpg)}"
ANTHROPIC_KEY="${ANTHROPIC_API_KEY:?set ANTHROPIC_API_KEY}"
ADMINS="${SUBSTRATUM_BOOTSTRAP_ADMINS:?set SUBSTRATUM_BOOTSTRAP_ADMINS to your email}"
SIGNIN_ID="${SUBSTRATUM_SIGNIN_CLIENT_ID:?}"; SIGNIN_SECRET="${SUBSTRATUM_SIGNIN_CLIENT_SECRET:?}"
GMAIL_ID="${SUBSTRATUM_GMAIL_CLIENT_ID:?}"; GMAIL_SECRET="${SUBSTRATUM_GMAIL_CLIENT_SECRET:?}"

IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/substratum/app:$(git rev-parse --short HEAD)"
RUNNER="substratum-runner@${PROJECT}.iam.gserviceaccount.com"
INVOKER="substratum-invoker@${PROJECT}.iam.gserviceaccount.com"
TOPIC="projects/${PROJECT}/topics/substratum-gmail"

gcloud config set project "$PROJECT" >/dev/null
gcloud artifacts repositories create substratum --repository-format=docker \
  --location="$REGION" 2>/dev/null || true

echo "==> Building $IMAGE"
gcloud builds submit --tag "$IMAGE" .

common_env="SUBSTRATUM_ENVIRONMENT=production"
common_env="${common_env},SUBSTRATUM_DATABASE_URL=${DATABASE_URL}"
common_env="${common_env},ANTHROPIC_API_KEY=${ANTHROPIC_KEY}"
common_env="${common_env},SUBSTRATUM_GCP_PROJECT=${PROJECT}"
common_env="${common_env},SUBSTRATUM_GCP_LOCATION=${REGION}"
common_env="${common_env},SUBSTRATUM_PUBSUB_TOPIC=${TOPIC}"
common_env="${common_env},SUBSTRATUM_TASKS_QUEUE=substratum-classify"
common_env="${common_env},SUBSTRATUM_TASKS_SERVICE_ACCOUNT=${INVOKER}"
common_env="${common_env},SUBSTRATUM_PUBSUB_PUSH_SERVICE_ACCOUNT=${INVOKER}"
common_env="${common_env},SUBSTRATUM_BOOTSTRAP_ADMINS=${ADMINS}"
common_env="${common_env},SUBSTRATUM_GMAIL_CLIENT_ID=${GMAIL_ID}"
common_env="${common_env},SUBSTRATUM_GMAIL_CLIENT_SECRET=${GMAIL_SECRET}"

secrets="SUBSTRATUM_TOKEN_ENCRYPTION_KEY=substratum-token-key:latest"
secrets="${secrets},SUBSTRATUM_SESSION_SECRET=substratum-session-secret:latest"

# Worker first: the web service needs its URL, and Pub/Sub needs it to exist.
echo "==> Deploying worker (private)"
gcloud run deploy substratum-worker \
  --image "$IMAGE" --region "$REGION" \
  --service-account "$RUNNER" \
  --no-allow-unauthenticated \
  --set-env-vars "SUBSTRATUM_SERVICE=worker,${common_env}" \
  --set-secrets "$secrets" \
  --min-instances=0 --max-instances=5 --quiet

WORKER_URL=$(gcloud run services describe substratum-worker --region "$REGION" --format='value(status.url)')

# Re-deploy with its own URL: the OIDC audience check needs to know it.
gcloud run services update substratum-worker --region "$REGION" \
  --update-env-vars "SUBSTRATUM_WORKER_BASE_URL=${WORKER_URL}" --quiet >/dev/null

echo "==> Deploying web (public)"
gcloud run deploy substratum-web \
  --image "$IMAGE" --region "$REGION" \
  --service-account "$RUNNER" \
  --allow-unauthenticated \
  --set-env-vars "SUBSTRATUM_SERVICE=web,SUBSTRATUM_WORKER_BASE_URL=${WORKER_URL},${common_env},SUBSTRATUM_SIGNIN_CLIENT_ID=${SIGNIN_ID},SUBSTRATUM_SIGNIN_CLIENT_SECRET=${SIGNIN_SECRET}" \
  --set-secrets "$secrets" \
  --min-instances=0 --max-instances=3 --quiet

WEB_URL=$(gcloud run services describe substratum-web --region "$REGION" --format='value(status.url)')
gcloud run services update substratum-web --region "$REGION" \
  --update-env-vars "SUBSTRATUM_PUBLIC_BASE_URL=${WEB_URL}" --quiet >/dev/null

echo "==> Letting the invoker call the worker"
gcloud run services add-iam-policy-binding substratum-worker --region "$REGION" \
  --member="serviceAccount:${INVOKER}" --role="roles/run.invoker" --quiet >/dev/null

echo "==> Pub/Sub push subscription"
gcloud pubsub subscriptions create substratum-gmail-push \
  --topic=substratum-gmail \
  --push-endpoint="${WORKER_URL}/pubsub/gmail" \
  --push-auth-service-account="$INVOKER" \
  --ack-deadline=60 2>/dev/null \
|| gcloud pubsub subscriptions update substratum-gmail-push \
  --push-endpoint="${WORKER_URL}/pubsub/gmail" \
  --push-auth-service-account="$INVOKER" >/dev/null

echo "==> Hourly watch renewal (Gmail expires a watch after 7 days)"
gcloud scheduler jobs create http substratum-renew-watch \
  --location="$REGION" --schedule="17 * * * *" \
  --uri="${WORKER_URL}/tasks/renew-watch" --http-method=POST \
  --oidc-service-account-email="$INVOKER" --oidc-token-audience="$WORKER_URL" 2>/dev/null \
|| gcloud scheduler jobs update http substratum-renew-watch \
  --location="$REGION" --schedule="17 * * * *" \
  --uri="${WORKER_URL}/tasks/renew-watch" \
  --oidc-service-account-email="$INVOKER" --oidc-token-audience="$WORKER_URL" >/dev/null

cat <<DONE

Web:    ${WEB_URL}
Worker: ${WORKER_URL}  (private)

Next:
  1. Add ${WEB_URL}/auth/callback and ${WEB_URL}/auth/gmail/callback
     as authorised redirect URIs on the two OAuth clients.
  2. Run the migrations:  SUBSTRATUM_DATABASE_URL=... alembic upgrade head
  3. Open ${WEB_URL}, sign in, and connect Gmail.
DONE
