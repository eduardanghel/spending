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
        for_each = local.api_env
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
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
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
# Each job runs its command through spending.jobrun, which waits for the proxy
# and stops it after a successful run (not after a failure, so the failing app
# container exits first and Cloud Run fails the task). jobrun's TCP wait covers
# readiness, so the app container has no depends_on: Cloud Run rejects one that
# names a container without a startup probe.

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
      vpc_access {
        network_interfaces {
          network    = google_compute_network.spending.id
          subnetwork = google_compute_subnetwork.run.id
        }
        egress = "PRIVATE_RANGES_ONLY"
      }
      containers {
        name    = "app"
        image   = var.image
        command = ["python", "-m", "spending.jobrun"]
        args    = ["deploy_migrate"]
        dynamic "env" {
          for_each = local.job_env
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
      containers {
        name  = local.proxy_container.name
        image = local.proxy_container.image
        args  = local.proxy_container.args
        resources {
          limits = { cpu = local.proxy_container.cpu, memory = local.proxy_container.memory }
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
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
}

# POST /sync and a manual `gcloud run jobs execute sync` start this job without
# overrides, so its runs record trigger=manual (spec 4.12). Neither the API's nor
# the scheduler's roles/run.invoker allows an args override.
resource "google_cloud_run_v2_job" "sync" {
  name                = "sync"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.jobs.email
      max_retries     = 0
      timeout         = "1800s"
      vpc_access {
        network_interfaces {
          network    = google_compute_network.spending.id
          subnetwork = google_compute_subnetwork.run.id
        }
        egress = "PRIVATE_RANGES_ONLY"
      }
      containers {
        name    = "app"
        image   = var.image
        command = ["python", "-m", "spending.jobrun"]
        args    = ["sync"]
        dynamic "env" {
          for_each = local.job_env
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
      containers {
        name  = local.proxy_container.name
        image = local.proxy_container.image
        args  = local.proxy_container.args
        resources {
          limits = { cpu = local.proxy_container.cpu, memory = local.proxy_container.memory }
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
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
}

# Cloud Scheduler starts this copy every six hours instead of `sync`, so only its
# runs record trigger=scheduler. It differs from `sync` in name and args alone
# (tests/test_infra_run.py checks), and runs take the same `sync` lock.
resource "google_cloud_run_v2_job" "sync_scheduled" {
  name                = "sync-scheduled"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.jobs.email
      max_retries     = 0
      timeout         = "1800s"
      vpc_access {
        network_interfaces {
          network    = google_compute_network.spending.id
          subnetwork = google_compute_subnetwork.run.id
        }
        egress = "PRIVATE_RANGES_ONLY"
      }
      containers {
        name    = "app"
        image   = var.image
        command = ["python", "-m", "spending.jobrun"]
        args    = ["sync", "--trigger", "scheduler"]
        dynamic "env" {
          for_each = local.job_env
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
      containers {
        name  = local.proxy_container.name
        image = local.proxy_container.image
        args  = local.proxy_container.args
        resources {
          limits = { cpu = local.proxy_container.cpu, memory = local.proxy_container.memory }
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
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
}

# Scheduler runs this daily. As with sync, a manual `gcloud run jobs execute daily`
# also records trigger=scheduler, which is accepted.
resource "google_cloud_run_v2_job" "daily" {
  name                = "daily"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.jobs.email
      max_retries     = 0
      timeout         = "900s"
      vpc_access {
        network_interfaces {
          network    = google_compute_network.spending.id
          subnetwork = google_compute_subnetwork.run.id
        }
        egress = "PRIVATE_RANGES_ONLY"
      }
      containers {
        name    = "app"
        image   = var.image
        command = ["python", "-m", "spending.jobrun"]
        args    = ["daily", "--trigger", "scheduler"]
        dynamic "env" {
          for_each = local.job_env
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
      containers {
        name  = local.proxy_container.name
        image = local.proxy_container.image
        args  = local.proxy_container.args
        resources {
          limits = { cpu = local.proxy_container.cpu, memory = local.proxy_container.memory }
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
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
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
      vpc_access {
        network_interfaces {
          network    = google_compute_network.spending.id
          subnetwork = google_compute_subnetwork.run.id
        }
        egress = "PRIVATE_RANGES_ONLY"
      }
      containers {
        name    = "app"
        image   = var.image
        command = ["python", "-m", "spending.jobrun"]
        args    = ["pytest", "-c", "tests/acceptance/pytest.ini", "tests/acceptance"]
        # The api's canonical URL, the one its `next` links start with.
        env {
          name  = "API_URL"
          value = local.api_base_url
        }
        env {
          name  = "ADMIN_URL"
          value = google_cloud_run_v2_service.admin.uri
        }
        # The hosts the api answers on, so the tests can check a forged one is refused
        # by Django and not only by Google's front end.
        env {
          name  = "API_ALLOWED_HOSTS"
          value = local.api_env.ALLOWED_HOSTS
        }
        # And the admin's, for the same check behind IAP.
        env {
          name  = "ADMIN_ALLOWED_HOSTS"
          value = local.admin_env.ALLOWED_HOSTS
        }
        # IAP keeps the tests out of the admin service, so they check its routes by
        # running this image's URL config with the role the admin service is given.
        env {
          name  = "ADMIN_SERVICE_ROLE"
          value = local.admin_env.SERVICE_ROLE
        }
        env {
          name  = "SECRET_PROBE_REF"
          value = google_secret_manager_secret.provider["acceptance-probe"].id
        }
        dynamic "env" {
          for_each = local.job_env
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
      containers {
        name  = local.proxy_container.name
        image = local.proxy_container.image
        args  = local.proxy_container.args
        resources {
          limits = { cpu = local.proxy_container.cpu, memory = local.proxy_container.memory }
        }
      }
    }
  }
  lifecycle {
    ignore_changes = [client, client_version]
  }
  depends_on = [
    google_project_iam_member.sql,
    google_secret_manager_secret_iam_member.django_secret_key,
    google_secret_manager_secret_iam_member.provider,
    google_sql_database.spending,
    google_sql_user.api,
    google_sql_user.jobs,
  ]
}
