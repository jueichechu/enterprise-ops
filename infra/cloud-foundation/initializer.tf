locals {
  database_secret_env = var.initializer_image == null ? {} : merge({
    ENTERPRISEOPS_DATABASE_ADMIN_DSN         = "db-admin"
    ENTERPRISEOPS_APPROVALS_DSN              = "db-approvals"
    ENTERPRISEOPS_SESSION_ISSUER_DSN         = "db-issuer"
    ENTERPRISEOPS_REHEARSAL_REVIEWER_SUBJECT = "review-subject"
  }, var.incident_rehearsal ? { ENTERPRISEOPS_GATE_SEED = "gate-seed" } : {})
}

resource "google_service_account" "initializer" {
  count = var.initializer_image == null ? 0 : 1

  account_id   = "${var.run_name}-db-init"
  display_name = "EnterpriseOps rehearsal database initializer"
}

resource "google_secret_manager_secret_iam_member" "initializer" {
  for_each = local.database_secret_env

  secret_id = google_secret_manager_secret.rehearsal[each.value].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.initializer[0].member
}

resource "google_cloud_run_v2_job" "initializer" {
  count = var.initializer_image == null ? 0 : 1

  name                = "${var.run_name}-db-init"
  location            = var.region
  deletion_protection = false

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.initializer[0].email
      timeout         = "180s"
      max_retries     = 0

      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"

        network_interfaces {
          subnetwork = google_compute_subnetwork.run.name
        }
      }

      containers {
        image   = var.initializer_image
        command = ["python"]
        args    = ["-m", "enterpriseops_demo.cloud_database"]

        resources {
          limits = { cpu = "1", memory = "512Mi" }
        }

        env {
          name  = "ENTERPRISEOPS_OIDC_ISSUER"
          value = "https://accounts.google.com"
        }

        env {
          name  = "ENTERPRISEOPS_REHEARSAL_DATABASE_HOST"
          value = google_compute_address.postgres.address
        }

        dynamic "env" {
          for_each = local.database_secret_env

          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.rehearsal[env.value].secret_id
                version = "1"
              }
            }
          }
        }
      }
    }
  }

  depends_on = [google_sql_database.checkpoints, google_compute_forwarding_rule.postgres, google_secret_manager_secret_iam_member.initializer]
}
