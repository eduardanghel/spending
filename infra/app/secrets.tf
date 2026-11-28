# Secret containers only. Values are added out-of-band and never reach state.

# Key for the provider secrets. 90-day rotation; Secret Manager re-wraps on
# its own. prevent_destroy because losing the key makes every secret unreadable.
resource "google_kms_key_ring" "spending" {
  name     = "spending"
  location = var.region

  depends_on = [google_project_service.app["cloudkms.googleapis.com"]]
}

resource "google_kms_crypto_key" "secrets" {
  name            = "secrets"
  key_ring        = google_kms_key_ring.spending.id
  rotation_period = "7776000s"

  lifecycle {
    prevent_destroy = true
  }
}

# The Secret Manager service agent must be able to use the key before any CMEK
# secret is created.
resource "google_project_service_identity" "secretmanager" {
  provider = google-beta
  service  = "secretmanager.googleapis.com"

  depends_on = [google_project_service.app["secretmanager.googleapis.com"]]
}

resource "google_kms_crypto_key_iam_member" "secretmanager" {
  crypto_key_id = google_kms_crypto_key.secrets.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = google_project_service_identity.secretmanager.member
}

locals {
  provider_secret_ids = ["enable-banking-key", "banksync-api-key", "simplefin-access-url", "schwab-tokens", "trading212-api-key", "apns-key"]
  provider_secrets    = var.env == "staging" ? concat(local.provider_secret_ids, ["acceptance-probe"]) : local.provider_secret_ids

  # jobs-runtime refreshes tokens, so it reads and writes versions. api-runtime
  # gets nothing. enable-banking-key is unused since the move to BankSync; the
  # M2 plan removes it once nothing refers to it.
  provider_secret_roles = ["roles/secretmanager.secretAccessor", "roles/secretmanager.secretVersionManager"]
  provider_secret_iam = merge(
    {
      for pair in setproduct(local.provider_secrets, local.provider_secret_roles) :
      "${pair[0]}-${pair[1]}" => { secret = pair[0], role = pair[1] }
    },
    # The acceptance test reads the key name back, which needs viewer.
    var.env == "staging" ? {
      "acceptance-probe-roles/secretmanager.viewer" = { secret = "acceptance-probe", role = "roles/secretmanager.viewer" }
    } : {},
  )
}

resource "google_secret_manager_secret" "provider" {
  for_each  = toset(local.provider_secrets)
  secret_id = each.value

  # A destroyed version stays recoverable for a day (R8). The probe holds
  # throwaway test data, so it destroys immediately.
  version_destroy_ttl = each.value == "acceptance-probe" ? null : "86400s"

  replication {
    user_managed {
      replicas {
        location = var.region
        customer_managed_encryption {
          kms_key_name = google_kms_crypto_key.secrets.id
        }
      }
    }
  }

  depends_on = [
    google_project_service.app["secretmanager.googleapis.com"],
    google_kms_crypto_key_iam_member.secretmanager,
  ]
}

resource "google_secret_manager_secret_iam_member" "provider" {
  for_each  = local.provider_secret_iam
  secret_id = google_secret_manager_secret.provider[each.value.secret].id
  role      = each.value.role
  member    = google_service_account.jobs.member
}

# --- django-secret-key ------------------------------------------------------
# Stays on Google-managed encryption (R7): it isn't a provider credential, and
# CMEK can't be added to an existing secret without recreating it, which would
# rotate the Django key.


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
