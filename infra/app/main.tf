# App layer: applied by CI (ci-deployer). Staging applies on every merge to
# main; prod applies only via a human-started "Deploy prod" run.
#
# The image is a variable so code and config always roll out together in one
# revision. Deploys pass the new image; CI plans pass the currently live one.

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
  common_env = {
    ENVIRONMENT          = var.env
    GOOGLE_CLOUD_PROJECT = var.project_id
  }
}

# --- Runtime identities (least privilege; see docs/spec.md Security) --------

resource "google_service_account" "api" {
  account_id   = "api-runtime"
  display_name = "Cloud Run API service"
}

resource "google_service_account" "jobs" {
  account_id   = "jobs-runtime"
  display_name = "Cloud Run jobs (migrate, sync, daily)"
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

# --- API service -------------------------------------------------------------

resource "google_cloud_run_v2_service" "api" {
  name                = "api"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = var.env == "prod"

  template {
    service_account = google_service_account.api.email
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    containers {
      image = var.image
      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }
      dynamic "env" {
        for_each = local.common_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name = "DJANGO_SECRET_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.django_secret_key.secret_id
            version = "latest"
          }
        }
      }
      startup_probe {
        http_get { path = "/health" }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
    ]
  }
  depends_on = [google_secret_manager_secret_iam_member.django_secret_key]
}

# /api is authenticated by Apple-verified JWT in the app, /callbacks by state
# + nonce, so the service is publicly invokable. /admin gets IAP (milestone 1).
resource "google_cloud_run_v2_service_iam_member" "public" {
  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# --- Jobs ----------------------------------------------------------------------

resource "google_cloud_run_v2_job" "migrate" {
  name                = "migrate"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.jobs.email
      max_retries     = 0
      timeout         = "600s"
      containers {
        image = var.image
        # Skips cleanly until Cloud SQL + DATABASE_URL exist (milestone 1).
        command = ["sh", "-c"]
        args    = ["if [ -n \"$DATABASE_URL\" ]; then python manage.py migrate --noinput; else echo 'DATABASE_URL unset; skipping migrations'; fi"]
        dynamic "env" {
          for_each = local.common_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name = "DJANGO_SECRET_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.django_secret_key.secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
    ]
  }
  depends_on = [google_secret_manager_secret_iam_member.django_secret_key]
}

# Acceptance tests (tests/acceptance) against the deployed API. Staging only:
# the deploy workflow executes it after the smoke test, and the verifier agent
# reads its logs. Never run against prod (real data).
resource "google_cloud_run_v2_job" "acceptance" {
  count               = var.env == "staging" ? 1 : 0
  name                = "acceptance"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.jobs.email
      max_retries     = 0
      timeout         = "900s"
      containers {
        image   = var.image
        command = ["pytest"]
        args    = ["-c", "tests/acceptance/pytest.ini", "tests/acceptance"]
        env {
          name  = "API_URL"
          value = google_cloud_run_v2_service.api.uri
        }
        dynamic "env" {
          for_each = local.common_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name = "DJANGO_SECRET_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.django_secret_key.secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }
  lifecycle {
    ignore_changes = [client, client_version]
  }
  depends_on = [google_secret_manager_secret_iam_member.django_secret_key]
}
