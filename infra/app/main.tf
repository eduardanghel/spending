# App layer: applied by CI (ci-deployer). Staging applies on every merge to
# staging; prod applies only via a human-started "Deploy prod" run on main.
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
    ENVIRONMENT             = var.env
    GOOGLE_CLOUD_PROJECT    = var.project_id
    SECRET_STORE            = "connections.secrets.SecretManagerStore"
    TIME_ZONE               = var.time_zone
    REPORTING_CURRENCY      = var.reporting_currency
    VALUATION_REMINDER_DAY  = tostring(var.valuation_reminder_day)
    LARGE_TRANSACTION_MINOR = tostring(var.large_transaction_minor)
  }

  # The api's deterministic host, built the way iap.tf builds the admin's. Terraform can't
  # read it off the service without a cycle, since the service's env needs it.
  api_host     = "api-${data.google_project.this.number}.${var.region}.run.app"
  api_base_url = "https://${local.api_host}"

  # The database is reached through the Cloud SQL Auth Proxy sidecar on
  # localhost, authenticating as the workload's IAM database user.
  api_env = merge(local.common_env, {
    DATABASE_URL    = "postgres://${urlencode(google_sql_user.api.name)}@127.0.0.1:5432/spending"
    CLOUD_SQL_PROXY = "1"
    SERVICE_ROLE    = "api"

    # POST /sync starts the sync job through the Run Admin API in this region.
    GOOGLE_CLOUD_REGION = var.region

    APPLE_AUDIENCES    = var.apple_audiences
    APPLE_ALLOWED_SUBS = var.apple_allowed_subs

    # Every absolute link the api hands out (pagination's `next`) starts with this, never
    # with the Host a request named. Settings refuse to start a deployed api without it.
    API_BASE_URL = local.api_base_url

    # The api answers only on its own hosts, and settings refuse to start a deployed api
    # without them.
    ALLOWED_HOSTS = join(",", concat([local.api_host], var.api_extra_hosts))
  })
  job_env = merge(local.common_env, {
    DATABASE_URL    = "postgres://${urlencode(google_sql_user.jobs.name)}@127.0.0.1:5432/spending"
    CLOUD_SQL_PROXY = "1"
    SERVICE_ROLE    = "job"
    DB_APP_ROLE     = google_sql_user.api.name

    BANKSYNC_REQUESTS_PER_MINUTE = tostring(var.banksync_requests_per_minute)

    CATEGORISER_MODEL    = var.categoriser_model
    CATEGORISER_LOCATION = var.categoriser_location

    APNS_KEY_ID         = var.apns_key_id
    APNS_TEAM_ID        = var.apns_team_id
    APNS_TOPIC          = var.apns_topic
    APNS_KEY_SECRET_REF = google_secret_manager_secret.provider["apns-key"].id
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
      # The proxy exports client metrics by default, and no runtime identity holds
      # monitoring.metricWriter, so every run logged a denied timeSeries.create.
      "--enable-builtin-metrics=false",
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
