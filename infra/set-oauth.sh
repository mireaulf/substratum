#!/usr/bin/env bash
# Attach the OAuth clients to the deployed web service.
#
# Separate from deploy.sh because of an ordering constraint: an OAuth client
# needs the web service's redirect URI, and that URL only exists after the
# first deploy. Re-run this whenever a client secret is rotated.
set -euo pipefail

PROJECT="${SUBSTRATUM_GCP_PROJECT:?set SUBSTRATUM_GCP_PROJECT}"
REGION="${SUBSTRATUM_GCP_LOCATION:-northamerica-northeast1}"
SIGNIN_ID="${SUBSTRATUM_SIGNIN_CLIENT_ID:?}"
SIGNIN_SECRET="${SUBSTRATUM_SIGNIN_CLIENT_SECRET:?}"
GMAIL_ID="${SUBSTRATUM_GMAIL_CLIENT_ID:?}"
GMAIL_SECRET="${SUBSTRATUM_GMAIL_CLIENT_SECRET:?}"

gcloud config set project "$PROJECT" >/dev/null

# Client secrets go to Secret Manager; only the (non-secret) client IDs are
# passed as environment variables.
for pair in "substratum-signin-secret:${SIGNIN_SECRET}" \
            "substratum-gmail-secret:${GMAIL_SECRET}"; do
  name="${pair%%:*}"; value="${pair#*:}"
  if gcloud secrets describe "$name" >/dev/null 2>&1; then
    printf '%s' "$value" | gcloud secrets versions add "$name" --data-file=- >/dev/null
  else
    printf '%s' "$value" | gcloud secrets create "$name" --data-file=- >/dev/null
  fi
  gcloud secrets add-iam-policy-binding "$name" \
    --member="serviceAccount:substratum-runner@${PROJECT}.iam.gserviceaccount.com" \
    --role="roles/secretmanager.secretAccessor" >/dev/null
done

gcloud run services update substratum-web --region "$REGION" --quiet \
  --update-env-vars "SUBSTRATUM_SIGNIN_CLIENT_ID=${SIGNIN_ID},SUBSTRATUM_GMAIL_CLIENT_ID=${GMAIL_ID}" \
  --update-secrets "SUBSTRATUM_SIGNIN_CLIENT_SECRET=substratum-signin-secret:latest,SUBSTRATUM_GMAIL_CLIENT_SECRET=substratum-gmail-secret:latest" \
  >/dev/null

# The worker refreshes access tokens, so it needs the Gmail client too.
gcloud run services update substratum-worker --region "$REGION" --quiet \
  --update-env-vars "SUBSTRATUM_GMAIL_CLIENT_ID=${GMAIL_ID}" \
  --update-secrets "SUBSTRATUM_GMAIL_CLIENT_SECRET=substratum-gmail-secret:latest" \
  >/dev/null

WEB_URL=$(gcloud run services describe substratum-web --region "$REGION" \
  --format='value(status.url)')
echo "OAuth clients attached. Open ${WEB_URL} and connect Gmail."
