output "api_url" { value = google_cloud_run_v2_service.api.uri }
output "sql_connection_name" { value = google_sql_database_instance.pg.connection_name }
output "db_users" {
  value = {
    api  = google_sql_user.api.name
    jobs = google_sql_user.jobs.name
  }
}
output "admin_url" { value = google_cloud_run_v2_service.admin.uri }
