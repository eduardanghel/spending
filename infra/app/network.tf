# Custom-mode VPC: Cloud Run reaches Cloud SQL's private IP over Direct VPC
# egress on this subnet, so the database never has a public address.
resource "google_compute_network" "spending" {
  name                    = "spending"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.app]
}

resource "google_compute_subnetwork" "run" {
  name          = "run-europe-west2"
  region        = var.region
  network       = google_compute_network.spending.id
  ip_cidr_range = "10.8.0.0/24"
}

# Private services access: the range Google allocates Cloud SQL addresses from.
resource "google_compute_global_address" "sql_psa" {
  name          = "sql-psa"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 20
  network       = google_compute_network.spending.id
  depends_on    = [google_project_service.app]
}

resource "google_service_networking_connection" "sql" {
  network                 = google_compute_network.spending.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.sql_psa.name]
  depends_on              = [google_project_service.app]
}
