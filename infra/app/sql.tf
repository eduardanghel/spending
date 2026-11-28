resource "google_sql_database_instance" "pg" {
  name             = "spending-pg16"
  region           = var.region
  database_version = "POSTGRES_16"
  # Prod only: staging must be destroyable. The Terraform argument stops
  # `terraform destroy`; the API setting stops deletion from the console or gcloud.
  deletion_protection = var.env == "prod"

  settings {
    # PG16 defaults to Enterprise Plus, which has no shared-core tiers.
    edition                     = "ENTERPRISE"
    tier                        = "db-f1-micro"
    deletion_protection_enabled = var.env == "prod"

    ip_configuration {
      ipv4_enabled    = false
      private_network = google_compute_network.spending.id
      ssl_mode        = "ENCRYPTED_ONLY"
    }

    database_flags {
      name  = "cloudsql.iam_authentication"
      value = "on"
    }

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
      start_time                     = "02:00"
    }

    # Sunday, 03:00 UTC.
    maintenance_window {
      day  = 7
      hour = 3
    }
  }

  depends_on = [google_service_networking_connection.sql, google_project_service.app]
}

resource "google_sql_database" "spending" {
  name     = "spending"
  instance = google_sql_database_instance.pg.name
}

# IAM database users: no passwords. jobs-runtime owns the schema and runs
# migrations; api-runtime gets DML only, via grant_db_access.
resource "google_sql_user" "api" {
  instance = google_sql_database_instance.pg.name
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
  name     = trimsuffix(google_service_account.api.email, ".gserviceaccount.com")
}

resource "google_sql_user" "jobs" {
  instance       = google_sql_database_instance.pg.name
  type           = "CLOUD_IAM_SERVICE_ACCOUNT"
  name           = trimsuffix(google_service_account.jobs.email, ".gserviceaccount.com")
  database_roles = ["cloudsqlsuperuser"]
}
