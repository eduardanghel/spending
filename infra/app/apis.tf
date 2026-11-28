# APIs the app uses. Add one here (and a depends_on from the resource that needs it)
# when a change needs a new Google API. CI's deployer can enable APIs in its own
# project, so this doesn't need Eddie. Never disable APIs here: removing one from
# the list leaves it enabled.
locals {
  apis = [
    "aiplatform.googleapis.com",
    "cloudkms.googleapis.com",
    "cloudscheduler.googleapis.com",
    "clouderrorreporting.googleapis.com",
    "compute.googleapis.com",
    "iap.googleapis.com",
    "logging.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
  ]
}

resource "google_project_service" "app" {
  for_each           = toset(local.apis)
  service            = each.value
  disable_on_destroy = false
}
