#!/usr/bin/env bash
# One-time (idempotent) human setup for one environment. Needs Owner on the
# project / billing access. Re-run after changing infra/bootstrap.
#
#   scripts/bootstrap-gcp.sh staging <project-id> <billing-account-id>
#   scripts/bootstrap-gcp.sh prod    <project-id> <billing-account-id> <staging-project-id>
set -euo pipefail
ENV=$1 PROJECT=$2 BILLING=$3 STAGING_PROJECT=${4:-}
REGION=europe-west2
REPO=eduardanghel/spending
BUCKET="$PROJECT-tfstate"
cd "$(dirname "$0")/.."

if ! gcloud projects describe "$PROJECT" >/dev/null 2>&1; then
  gcloud projects create "$PROJECT" --name "spending-$ENV"
fi
if [ "$(gcloud billing projects describe "$PROJECT" --format 'value(billingAccountName)')" != "billingAccounts/$BILLING" ]; then
  gcloud billing projects link "$PROJECT" --billing-account "$BILLING" >/dev/null
fi
gcloud services enable storage.googleapis.com serviceusage.googleapis.com \
  cloudresourcemanager.googleapis.com secretmanager.googleapis.com --project "$PROJECT"

if ! gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://$BUCKET" --project "$PROJECT" --location "$REGION" \
    --uniform-bucket-level-access --public-access-prevention
  gcloud storage buckets update "gs://$BUCKET" --versioning
fi

repo_id=$(gh api "repos/$REPO" --jq .id)
owner_id=$(gh api "repos/$REPO" --jq .owner.id)

(
  cd infra/bootstrap
  terraform init -input=false -reconfigure -backend-config="bucket=$BUCKET" -backend-config="prefix=bootstrap"
  terraform apply -input=false -auto-approve \
    -var "project_id=$PROJECT" -var "env=$ENV" -var "state_bucket=$BUCKET" \
    -var "github_repository_id=$repo_id" -var "github_owner_user_id=$owner_id" \
    -var "staging_project_id=$STAGING_PROJECT"
)

# Create the (empty) app-layer state so the read-only CI identity can plan.
terraform -chdir=infra/app init -input=false -reconfigure \
  -backend-config="bucket=$BUCKET" -backend-config="prefix=app" >/dev/null
rm -rf infra/app/.terraform

# Django secret key: created once, out of Terraform state.
if ! gcloud secrets describe django-secret-key --project "$PROJECT" >/dev/null 2>&1; then
  gcloud secrets create django-secret-key --project "$PROJECT" \
    --replication-policy user-managed --locations "$REGION"
fi
if ! gcloud secrets versions list django-secret-key --project "$PROJECT" --format 'value(name)' | grep -q .; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(50), end="")' | \
    gcloud secrets versions add django-secret-key --project "$PROJECT" --data-file=-
fi

# One budget across both projects, with email alerts to the billing admins.
if [ "$ENV" = prod ]; then
  gcloud services enable billingbudgets.googleapis.com --project "$STAGING_PROJECT"
  if ! gcloud billing budgets list --billing-account "$BILLING" --billing-project "$STAGING_PROJECT" \
      --format 'value(displayName)' | grep -qx 'spending (staging + prod)'; then
    gcloud billing budgets create --billing-account "$BILLING" --billing-project "$STAGING_PROJECT" \
      --display-name "spending (staging + prod)" --budget-amount 40GBP \
      --threshold-rule percent=0.5 --threshold-rule percent=0.9 --threshold-rule percent=1.0 \
      --threshold-rule percent=1.0,basis=forecasted-spend \
      --filter-projects "projects/$STAGING_PROJECT,projects/$PROJECT"
  fi
fi

# Publish non-secret identifiers to GitHub for the workflows.
K=$(echo "$ENV" | tr '[:lower:]' '[:upper:]')
out() { terraform -chdir=infra/bootstrap output -raw "$1"; }
gh variable set "GCP_${K}_PROJECT" -R "$REPO" --body "$PROJECT"
gh variable set "GCP_${K}_STATE_BUCKET" -R "$REPO" --body "$BUCKET"
gh variable set "GCP_${K}_WIF" -R "$REPO" --body "$(out wif_provider)"
gh variable set "GCP_${K}_READER" -R "$REPO" --body "$(out reader_sa)"
gh variable set "GCP_${K}_DEPLOYER" -R "$REPO" --body "$(out deployer_sa)"
gh variable set OWNER_USER_ID -R "$REPO" --body "$owner_id"
echo "bootstrap $ENV done: $PROJECT"
