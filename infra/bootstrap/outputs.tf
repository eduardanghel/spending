output "wif_provider" { value = google_iam_workload_identity_pool_provider.github.name }
output "reader_sa" { value = google_service_account.reader.email }
output "deployer_sa" { value = google_service_account.deployer.email }
output "registry" { value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}" }
