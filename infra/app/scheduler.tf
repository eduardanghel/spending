# --- Scheduled jobs ----------------------------------------------------------
# Scheduler calls the Cloud Run Admin API with an empty body, so the jobs run
# with their own args. roles/run.invoker includes run.jobs.run (checked in the
# M1 plan, task 5.1) and is granted on just these two jobs. The Scheduler job
# named sync starts the Cloud Run job sync-scheduled, whose args record
# trigger=scheduler (run.tf).

locals {
  scheduled_jobs = {
    sync  = { job = google_cloud_run_v2_job.sync_scheduled, schedule = "0 */6 * * *" }
    daily = { job = google_cloud_run_v2_job.daily, schedule = "30 6 * * *" }
  }
}

resource "google_cloud_run_v2_job_iam_member" "scheduler" {
  for_each = local.scheduled_jobs
  name     = each.value.job.name
  location = var.region
  role     = "roles/run.invoker"
  member   = google_service_account.scheduler.member
}

resource "google_cloud_scheduler_job" "job" {
  for_each  = local.scheduled_jobs
  name      = each.key
  region    = var.region
  schedule  = each.value.schedule
  time_zone = var.time_zone

  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${each.value.job.name}:run"
    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }

  depends_on = [
    google_project_service.app,
    google_cloud_run_v2_job_iam_member.scheduler,
  ]
}
