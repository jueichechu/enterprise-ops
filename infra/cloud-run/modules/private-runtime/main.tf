variable "name" { type = string }
variable "region" { type = string }
variable "subnet" { type = string }
variable "image" { type = string }
variable "env" { type = map(string) }
variable "secrets" { type = map(object({ secret = string, version = string })) }
variable "deletion_protection" { type = bool }

resource "google_service_account" "runtime" {
  account_id   = var.name
  display_name = var.name
}

resource "google_secret_manager_secret_iam_member" "runtime" {
  for_each  = var.secrets
  secret_id = each.value.secret
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.runtime.member
}

resource "google_cloud_run_v2_service" "runtime" {
  name                 = var.name
  location             = var.region
  deletion_protection  = var.deletion_protection
  ingress              = "INGRESS_TRAFFIC_INTERNAL_ONLY"
  invoker_iam_disabled = false

  scaling { max_instance_count = 1 }
  template {
    service_account                  = google_service_account.runtime.email
    timeout                          = "60s"
    max_instance_request_concurrency = 2

    vpc_access {
      egress = "ALL_TRAFFIC"
      network_interfaces { subnetwork = var.subnet }
    }
    containers {
      image = var.image
      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = true
      }
      startup_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        period_seconds    = 5
        timeout_seconds   = 2
        failure_threshold = 12
      }
      dynamic "env" {
        for_each = var.env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = var.secrets
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value.secret
              version = env.value.version
            }
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.runtime]
}

output "member" { value = google_service_account.runtime.member }
output "name" { value = google_cloud_run_v2_service.runtime.name }
output "uri" { value = google_cloud_run_v2_service.runtime.uri }
