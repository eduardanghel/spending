# Bootstrap: applied ONCE per environment by a human with Owner credentials
# (scripts/bootstrap-gcp.sh). CI cannot modify this layer, so agents cannot
# widen their own permissions or the prod deploy gate.

terraform {
  required_version = ">= 1.9"
  backend "gcs" {}
  required_providers {
    google = { source = "hashicorp/google", version = "~> 7.0" }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  # Only what bootstrap itself needs. Every other API is enabled in infra/app,
  # where agents can add them through a reviewed PR.
  services = [
    "artifactregistry.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "serviceusage.googleapis.com",
    "sts.googleapis.com",
  ]
  pool = google_iam_workload_identity_pool.github.name
  # Who may impersonate the deployer, as a principalSet over a mapped attribute.
  #   staging: any workflow run on staging (push, or dispatch by the orchestrator)
  #   prod:    only a workflow_dispatch on main started by the human owner
  deployer_member = (var.env == "prod"
    ? "principalSet://iam.googleapis.com/${local.pool}/attribute.human_dispatch/${var.github_repository_id}:refs/heads/main:${var.github_owner_user_id}:workflow_dispatch"
    : "principalSet://iam.googleapis.com/${local.pool}/attribute.repo_ref/${var.github_repository_id}:refs/heads/staging"
  )
}

# The original resource enabled every API. Forget it without disabling anything;
# the smaller set below and infra/app/apis.tf take over.
removed {
  from = google_project_service.this
  lifecycle {
    destroy = false
  }
}

resource "google_project_service" "bootstrap" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  display_name              = "GitHub Actions"
  depends_on                = [google_project_service.bootstrap]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-actions"
  display_name                       = "GitHub Actions OIDC"
  attribute_mapping = {
    "google.subject"           = "assertion.sub"
    "attribute.repository_id"  = "assertion.repository_id"
    "attribute.repo_ref"       = "assertion.repository_id + ':' + assertion.ref"
    "attribute.human_dispatch" = "assertion.repository_id + ':' + assertion.ref + ':' + assertion.actor_id + ':' + assertion.event_name"
  }
  # Pin by numeric IDs so a renamed/recreated repo with the same name can't get in.
  # Prod also refuses jobs on self-hosted runners: the pipeline's own runner box runs
  # agent-written code, so prod credentials only ever reach GitHub's hosted runners.
  attribute_condition = join(" && ", compact([
    "assertion.repository_owner_id == '${var.github_owner_user_id}'",
    "assertion.repository_id == '${var.github_repository_id}'",
    var.env == "prod" ? "assertion.runner_environment == 'github-hosted'" : "",
  ]))
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

# --- Service accounts -------------------------------------------------------

# Read-only: terraform plan on PRs, agents reading logs/errors while debugging.
resource "google_service_account" "reader" {
  account_id   = "ci-reader"
  display_name = "CI reader (terraform plan, logs)"
}

# Full deployer: terraform apply + image deploys. Gated by local.deployer_member.
resource "google_service_account" "deployer" {
  account_id   = "ci-deployer"
  display_name = "CI deployer (terraform apply, deploy)"
}

resource "google_project_iam_member" "reader" {
  for_each = toset([
    "roles/viewer",
    "roles/iam.securityReviewer",
    "roles/logging.viewer",
    "roles/errorreporting.viewer",
  ])
  project = var.project_id
  role    = each.value
  member  = google_service_account.reader.member
}

resource "google_project_iam_member" "deployer" {
  project = var.project_id
  role    = "roles/owner"
  member  = google_service_account.deployer.member
}

resource "google_storage_bucket_iam_member" "reader_state" {
  bucket = var.state_bucket
  role   = "roles/storage.objectViewer"
  member = google_service_account.reader.member
}

resource "google_service_account_iam_member" "reader_wif" {
  service_account_id = google_service_account.reader.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${local.pool}/attribute.repository_id/${var.github_repository_id}"
}

resource "google_service_account_iam_member" "deployer_wif" {
  service_account_id = google_service_account.deployer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = local.deployer_member
}

# --- Artifact Registry (pushed to before the app layer is applied) ----------

resource "google_artifact_registry_repository" "app" {
  repository_id = "app"
  format        = "DOCKER"
  location      = var.region
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions { keep_count = 30 }
  }
  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition { older_than = "2592000s" }
  }
  depends_on = [google_project_service.bootstrap]
}

# Prod promotes the exact image staging tested, so it reads staging's registry.
resource "google_artifact_registry_repository_iam_member" "prod_reads_staging" {
  count      = var.env == "prod" ? 1 : 0
  project    = var.staging_project_id
  location   = var.region
  repository = "app"
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.deployer.member
}
