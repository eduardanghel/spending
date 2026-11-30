# --- Admin service, behind Identity-Aware Proxy ---------------------------------
# The admin is its own Cloud Run service so IAP can guard the whole thing and the
# public API stays free of it. IAP checks who you are, then the app checks the
# signed IAP header again (spending/iap.py). With no admin_members, IAP admits
# nobody, which is the safe default until Eddie names an account.

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  admin_env = merge(local.api_env, {
    SERVICE_ROLE         = "admin"
    IAP_AUDIENCE         = "/projects/${data.google_project.this.number}/locations/${var.region}/services/admin"
    ADMIN_EMAILS         = join(",", [for m in var.admin_members : lower(trimprefix(m, "user:"))])
    CSRF_TRUSTED_ORIGINS = "https://admin-${data.google_project.this.number}.${var.region}.run.app"

    # IAP passes the browser's Host through, so the admin answers only on its own hosts
    # (settings refuse to start a deployed admin without them). It must not inherit the
    # api's, which admin_env would otherwise take from api_env.
    ALLOWED_HOSTS = join(",", concat(
      ["admin-${data.google_project.this.number}.${var.region}.run.app"],
      var.admin_extra_hosts,
    ))
  })
}

resource "google_cloud_run_v2_service" "admin" {
  name                = "admin"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = var.env == "prod"
  iap_enabled         = true

  template {
    service_account = google_service_account.api.email
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }
    vpc_access {
      network_interfaces {
        network    = google_compute_network.spending.id
        subnetwork = google_compute_subnetwork.run.id
      }
      egress = "PRIVATE_RANGES_ONLY"
    }
    containers {
      name       = "app"
      image      = var.image
      depends_on = [local.proxy_container.name]
      ports {
        container_port = 8080
      }
      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }
      dynamic "env" {
        for_each = local.admin_env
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
    containers {
      name  = local.proxy_container.name
      image = local.proxy_container.image
      args  = local.proxy_container.args
      resources {
        limits = { cpu = local.proxy_container.cpu, memory = local.proxy_container.memory }
      }
      startup_probe {
        http_get {
          path = local.proxy_container.startup_path
          port = local.proxy_container.startup_port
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
  depends_on = [
    google_project_service.app["iap.googleapis.com"],
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
}

# IAP calls the service as its own service agent, so that agent needs invoker.
# There is deliberately no allUsers binding on admin.
resource "google_project_service_identity" "iap" {
  provider   = google-beta
  project    = var.project_id
  service    = "iap.googleapis.com"
  depends_on = [google_project_service.app["iap.googleapis.com"]]
}

resource "google_cloud_run_v2_service_iam_member" "admin_iap_invoker" {
  name     = google_cloud_run_v2_service.admin.name
  location = var.region
  role     = "roles/run.invoker"
  member   = google_project_service_identity.iap.member
}

resource "google_iap_web_cloud_run_service_iam_member" "admin" {
  for_each               = toset(var.admin_members)
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.admin.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = each.value
}
