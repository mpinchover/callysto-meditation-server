gcloud run deploy meditate-now-server \
  --source . \
  --region us-central1 \
  --allow-unauthenticated

# Browser uploads: signed PUT from `/upload-audio/prepare` needs bucket CORS + (on Cloud Run) IAM SignBlob
# or `GCS_SIGNING_SERVICE_ACCOUNT` — see app.py `_generate_v4_put_signed_url`.
