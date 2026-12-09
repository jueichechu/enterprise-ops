output "subnet_name" {
  description = "Subnet to use for the dashboard and private API."
  value       = google_compute_subnetwork.run.name
}

output "image_repository" {
  description = "Registry prefix for the reviewed dashboard and API images."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "postgres" {
  description = "Private PostgreSQL connectivity and instance status inputs."
  value = {
    database   = google_sql_database.rehearsal.name
    host       = google_compute_address.postgres.address
    port       = 5432
    instance   = google_sql_database_instance.rehearsal.name
    psc_status = google_compute_forwarding_rule.postgres.psc_connection_status
  }
}

output "secret_ids" {
  description = "Secret Manager IDs without secret versions or values."
  value       = { for key, secret in google_secret_manager_secret.rehearsal : key => secret.secret_id }
}
