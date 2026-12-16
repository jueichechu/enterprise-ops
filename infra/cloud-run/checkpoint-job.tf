variable "checkpoint_initializer" {
  description = "Optional one-shot migration job for an existing dedicated checkpoint database."
  type = object({
    owner_dsn    = object({ secret = string, version = string })
    database     = string
    runtime_role = string
  })
  default = null
  validation {
    condition = var.checkpoint_initializer == null ? true : (
      var.incident_runtime != null &&
      can(regex("^[A-Za-z0-9_-]{1,255}$", var.checkpoint_initializer.owner_dsn.secret)) &&
      can(regex("^[1-9][0-9]*$", var.checkpoint_initializer.owner_dsn.version)) &&
      can(regex("^[a-z_][a-z0-9_]{0,62}$", var.checkpoint_initializer.database)) &&
      can(regex("^[a-z_][a-z0-9_]{0,62}$", var.checkpoint_initializer.runtime_role)) &&
      !contains(concat([for ref in values(var.secrets) : ref.secret if ref != null],
        try([var.incident_runtime.checkpoint_dsn.secret, var.incident_runtime.service_key.secret], [])
      ), var.checkpoint_initializer.owner_dsn.secret)
    )
    error_message = "Configure the incident services, a separate numbered owner secret, database name and runtime role."
  }
}

resource "google_service_account" "checkpoint_init" {
  count        = var.checkpoint_initializer == null ? 0 : 1
  account_id   = "${var.name_prefix}-ck-init"
  display_name = "Incident checkpoint initializer"
}

resource "google_secret_manager_secret_iam_member" "checkpoint_init" {
  count     = var.checkpoint_initializer == null ? 0 : 1
  secret_id = var.checkpoint_initializer.owner_dsn.secret
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.checkpoint_init[0].member
}

resource "google_cloud_run_v2_job" "checkpoint_init" {
  count               = var.checkpoint_initializer == null ? 0 : 1
  name                = "${var.name_prefix}-ck-init"
  location            = var.region
  deletion_protection = var.deletion_protection

  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = google_service_account.checkpoint_init[0].email
      timeout         = "180s"
      max_retries     = 0
      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces { subnetwork = data.google_compute_subnetwork.services.name }
      }
      containers {
        image   = var.incident_runtime.specialist_image
        command = ["python", "-m", "enterpriseops_incident.incident_runtime"]
        args    = ["setup", "--database", var.checkpoint_initializer.database, "--runtime-role", var.checkpoint_initializer.runtime_role]
        resources { limits = { cpu = "1", memory = "1Gi" } }
        env {
          name = "ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN"
          value_source {
            secret_key_ref {
              secret  = var.checkpoint_initializer.owner_dsn.secret
              version = var.checkpoint_initializer.owner_dsn.version
            }
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.checkpoint_init]
}
