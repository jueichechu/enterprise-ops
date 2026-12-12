resource "google_compute_network" "rehearsal" {
  name                    = "${var.run_name}-vpc"
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "run" {
  name                     = "${var.run_name}-run"
  region                   = var.region
  network                  = google_compute_network.rehearsal.id
  ip_cidr_range            = var.incident_rehearsal ? "10.146.0.0/24" : "10.146.0.0/26"
  private_ip_google_access = true
}

resource "google_compute_router" "rehearsal" {
  name    = "${var.run_name}-router"
  region  = var.region
  network = google_compute_network.rehearsal.id
}

resource "google_compute_address" "nat" {
  name   = "${var.run_name}-nat-ip"
  region = var.region
}

resource "google_compute_router_nat" "rehearsal" {
  name                               = "${var.run_name}-nat"
  router                             = google_compute_router.rehearsal.name
  region                             = var.region
  nat_ip_allocate_option             = "MANUAL_ONLY"
  nat_ips                            = [google_compute_address.nat.self_link]
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"

  subnetwork {
    name                    = google_compute_subnetwork.run.id
    source_ip_ranges_to_nat = ["PRIMARY_IP_RANGE"]
  }
}

resource "google_sql_database_instance" "rehearsal" {
  name                     = "${var.run_name}-pg"
  region                   = var.region
  database_version         = "POSTGRES_18"
  deletion_protection      = false
  root_password_wo         = var.database_admin_password
  root_password_wo_version = 1

  settings {
    edition                     = "ENTERPRISE"
    tier                        = "db-f1-micro"
    availability_type           = "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = false
    deletion_protection_enabled = false
    retain_backups_on_delete    = false

    backup_configuration {
      enabled                        = false
      point_in_time_recovery_enabled = false
    }

    final_backup_config {
      enabled = false
    }

    ip_configuration {
      ipv4_enabled = false
      ssl_mode     = "ENCRYPTED_ONLY"

      psc_config {
        psc_enabled               = true
        allowed_consumer_projects = [var.project_id]
      }
    }
  }
}

resource "google_sql_database" "rehearsal" {
  name     = "enterpriseops"
  instance = google_sql_database_instance.rehearsal.name
}

resource "google_compute_address" "postgres" {
  name         = "${var.run_name}-pg-ip"
  region       = var.region
  address_type = "INTERNAL"
  subnetwork   = google_compute_subnetwork.run.id
  address      = cidrhost(google_compute_subnetwork.run.ip_cidr_range, 5)
}

resource "google_service_directory_namespace" "postgres" {
  namespace_id = "${var.run_name}-pg"
  location     = var.region
}

resource "google_compute_forwarding_rule" "postgres" {
  name                  = "${var.run_name}-pg"
  region                = var.region
  network               = google_compute_network.rehearsal.id
  ip_address            = google_compute_address.postgres.self_link
  target                = google_sql_database_instance.rehearsal.psc_service_attachment_link
  load_balancing_scheme = ""
  no_automate_dns_zone  = true

  service_directory_registrations {
    namespace = google_service_directory_namespace.postgres.namespace_id
  }
}

resource "google_artifact_registry_repository" "images" {
  location      = var.region
  repository_id = "${var.run_name}-images"
  format        = "DOCKER"
}

resource "google_secret_manager_secret" "rehearsal" {
  for_each = setunion(toset(["db-admin", "db-approvals", "db-issuer", "oidc-client", "review-subject"]),
  var.incident_rehearsal ? toset(["gate-seed", "ck-owner", "ck-writer", "db-worker", "incident-key", "north-session", "south-session"]) : toset([]))
  secret_id = "${var.run_name}-${each.key}"

  replication {
    auto {}
  }
}

resource "google_sql_database" "checkpoints" {
  count = var.incident_rehearsal ? 1 : 0
  # The dedicated owner prevents individual API deletion. Destroy the disposable parent instance instead.
  deletion_policy = "ABANDON"
  name            = "incident_checkpoints"
  instance        = google_sql_database_instance.rehearsal.name
}
