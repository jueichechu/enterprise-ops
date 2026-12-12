mock_provider "google" {}

variables {
  project_id              = "example-ops-dev"
  region                  = "us-west1"
  run_name                = "eops-m0-example"
  database_admin_password = "mock-only-database-password"
}

run "bounded_private_foundation" {
  command = plan

  assert {
    condition = (
      google_compute_subnetwork.run.private_ip_google_access &&
      google_compute_subnetwork.run.ip_cidr_range == "10.146.0.0/26" &&
      google_compute_router_nat.rehearsal.source_subnetwork_ip_ranges_to_nat == "LIST_OF_SUBNETWORKS" &&
      length(google_compute_router_nat.rehearsal.nat_ips) == 1 &&
      google_compute_address.postgres.address_type == "INTERNAL" &&
      google_compute_address.postgres.address == "10.146.0.5"
    )
    error_message = "The rehearsal needs a scoped NAT and a private PostgreSQL endpoint."
  }

  assert {
    condition = (
      !google_sql_database_instance.rehearsal.settings[0].ip_configuration[0].ipv4_enabled &&
      google_sql_database_instance.rehearsal.settings[0].ip_configuration[0].ssl_mode == "ENCRYPTED_ONLY" &&
      toset(one(google_sql_database_instance.rehearsal.settings[0].ip_configuration[0].psc_config).allowed_consumer_projects) == toset([var.project_id]) &&
      !google_sql_database_instance.rehearsal.settings[0].disk_autoresize &&
      !google_sql_database_instance.rehearsal.settings[0].backup_configuration[0].enabled &&
      length(google_cloud_run_v2_job.initializer) == 0
    )
    error_message = "Keep the database private and disposable. Wait for the initializer image before creating the job."
  }
}

run "one_private_database_initialization_job" {
  command = plan

  variables {
    initializer_image = "us-west1-docker.pkg.dev/example-ops-dev/eops-m0-example-images/db-init@sha256:1111111111111111111111111111111111111111111111111111111111111111"
  }

  assert {
    condition = (
      google_cloud_run_v2_job.initializer[0].template[0].task_count == 1 &&
      google_cloud_run_v2_job.initializer[0].template[0].template[0].max_retries == 0 &&
      google_cloud_run_v2_job.initializer[0].template[0].template[0].timeout == "180s" &&
      toset([for grant in google_secret_manager_secret_iam_member.initializer : grant.secret_id]) == toset([
        for key in ["db-admin", "db-approvals", "db-issuer", "review-subject"] : "${var.run_name}-${key}"
      ])
    )
    error_message = "The database initializer must use one bounded task and only the four required secrets."
  }
}

run "dispose_checkpoints_with_instance" {
  command = plan
  variables {
    incident_rehearsal = true
  }
  assert {
    condition = (
      google_sql_database.checkpoints[0].deletion_policy == "ABANDON" &&
      !google_sql_database_instance.rehearsal.deletion_protection &&
      !google_sql_database_instance.rehearsal.settings[0].deletion_protection_enabled
    )
    error_message = "The disposable instance must own teardown of the separately owned checkpoint database."
  }
}
