# --- Runtime identities (least privilege; see docs/spec.md Security) --------

resource "google_service_account" "api" {
  account_id   = "api-runtime"
  display_name = "Cloud Run API service"
}

resource "google_service_account" "jobs" {
  account_id   = "jobs-runtime"
  display_name = "Cloud Run jobs (migrate, sync, daily)"
}

resource "google_service_account" "scheduler" {
  account_id   = "scheduler"
  display_name = "Cloud Scheduler (starts the sync and daily jobs)"
}

# Both runtime identities reach Cloud SQL through the proxy sidecar and log in
# with IAM database auth, so neither needs a password.
locals {
  sql_roles = ["roles/cloudsql.client", "roles/cloudsql.instanceUser"]
  runtime_members = {
    api  = google_service_account.api.member
    jobs = google_service_account.jobs.member
  }
}

resource "google_project_iam_member" "sql" {
  for_each = {
    for pair in setproduct(keys(local.runtime_members), local.sql_roles) :
    "${pair[0]}-${pair[1]}" => { member = local.runtime_members[pair[0]], role = pair[1] }
  }
  project = var.project_id
  role    = each.value.role
  member  = each.value.member
}

# The jobs call Gemini on Vertex AI to categorise rows. The API service never does.
resource "google_project_iam_member" "jobs_vertex" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = google_service_account.jobs.member

  depends_on = [google_project_service.app]
}

# POST /sync starts the sync job itself (spec 4.12). roles/run.invoker includes
# run.jobs.run, and it is granted on this one job, so the API can't start any other.
resource "google_cloud_run_v2_job_iam_member" "api_sync" {
  name     = google_cloud_run_v2_job.sync.name
  location = var.region
  role     = "roles/run.invoker"
  member   = google_service_account.api.member
}
