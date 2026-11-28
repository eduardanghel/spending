# App layer: applied by CI (ci-deployer). Staging applies on every merge to
# main; prod applies only via a human-started "Deploy prod" run.
#
# The image is a variable so code and config always roll out together in one
# revision. Deploys pass the new image; CI plans pass the currently live one.

terraform {
  required_version = ">= 1.9"
  backend "gcs" {}
  required_providers {
    google      = { source = "hashicorp/google", version = "~> 7.0" }
    google-beta = { source = "hashicorp/google-beta", version = "~> 7.0" }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

provider "google-beta" {
  project = var.project_id
  region  = var.region
}

locals {
  common_env = {
    ENVIRONMENT          = var.env
    GOOGLE_CLOUD_PROJECT = var.project_id
  }

  # The database is reached through the Cloud SQL Auth Proxy sidecar on
  # localhost, authenticating as the workload's IAM database user.
  api_env = merge(local.common_env, {
    DATABASE_URL    = "postgres://${urlencode(google_sql_user.api.name)}@127.0.0.1:5432/spending"
    CLOUD_SQL_PROXY = "1"
    SERVICE_ROLE    = "api"
  })
  job_env = merge(local.common_env, {
    DATABASE_URL    = "postgres://${urlencode(google_sql_user.jobs.name)}@127.0.0.1:5432/spending"
    CLOUD_SQL_PROXY = "1"
    SERVICE_ROLE    = "job"
    DB_APP_ROLE     = google_sql_user.api.name
  })

  # One definition of the proxy sidecar, used by every service and job.
  # Terraform can't splice a block from a local, so each resource writes its own
  # containers block and fills every value from here.
  proxy_container = {
    name  = "cloud-sql-proxy"
    image = "gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.28.1"
    args = [
      "--private-ip",
      "--auto-iam-authn",
      "--health-check",
      "--http-address=0.0.0.0",
      "--quitquitquit",
      google_sql_database_instance.pg.connection_name,
    ]
    # Below 1 vCPU, Cloud Run adds rules (concurrency 1, first-generation runtime,
    # request billing) and doesn't say whether they apply per container. A whole
    # vCPU keeps the unattended apply clear of that.
    cpu          = "1"
    memory       = "256Mi"
    startup_path = "/startup"
    startup_port = 9090
  }
}

# --- Secrets (containers only; values are added out-of-band, never in state) -

# Created (with its first value) by scripts/bootstrap-gcp.sh; adopted here.
import {
  to = google_secret_manager_secret.django_secret_key
  id = "projects/${var.project_id}/secrets/django-secret-key"
}

resource "google_secret_manager_secret" "django_secret_key" {
  secret_id = "django-secret-key"
  replication {
    user_managed {
      replicas { location = var.region }
    }
  }
}

resource "google_secret_manager_secret_iam_member" "django_secret_key" {
  for_each  = { api = google_service_account.api.member, jobs = google_service_account.jobs.member }
  secret_id = google_secret_manager_secret.django_secret_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value
}
