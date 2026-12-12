data "google_project" "deployment" {
  project_id = var.project_id
}

data "google_compute_subnetwork" "services" {
  project = var.project_id
  region  = var.region
  name    = var.subnet_name
}

locals {
  dashboard_name   = "${var.name_prefix}-dashboard"
  dashboard_origin = "https://${local.dashboard_name}-${data.google_project.deployment.number}.${var.region}.run.app"

  review_origin = var.dashboard_proxy_port == null ? local.dashboard_origin : "http://localhost:${var.dashboard_proxy_port}"

  oidc_env = {
    ENTERPRISEOPS_OIDC_ISSUER   = var.oidc.issuer
    ENTERPRISEOPS_OIDC_AUDIENCE = var.oidc.client_id
  }

  api_secrets = {
    for name, reference in {
      ENTERPRISEOPS_APPROVALS_DSN      = var.secrets.approvals
      ENTERPRISEOPS_SESSION_ISSUER_DSN = var.secrets.issuer
      ENTERPRISEOPS_PROPOSALS_DSN      = var.secrets.proposals
    } : name => reference if reference != null
  }
}

resource "google_service_account" "dashboard" {
  account_id   = local.dashboard_name
  display_name = "EnterpriseOps dashboard runtime"
}

resource "google_service_account" "api" {
  account_id   = "${var.name_prefix}-api"
  display_name = "EnterpriseOps API runtime"
}

resource "google_secret_manager_secret_iam_member" "api" {
  for_each = local.api_secrets

  secret_id = each.value.secret
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.api.member
}

resource "google_secret_manager_secret_iam_member" "dashboard" {
  secret_id = var.secrets.oidc_client.secret
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.dashboard.member
}

resource "google_cloud_run_v2_service" "api" {
  name                 = google_service_account.api.account_id
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_INTERNAL_ONLY"
  invoker_iam_disabled = false
  deletion_protection  = var.deletion_protection

  scaling {
    max_instance_count = 1
  }

  template {
    service_account                  = google_service_account.api.email
    max_instance_request_concurrency = 4

    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"

      network_interfaces {
        subnetwork = data.google_compute_subnetwork.services.name
      }
    }

    containers {
      image = var.images.api

      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }

      startup_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        timeout_seconds   = 2
        period_seconds    = 5
        failure_threshold = 6
      }

      dynamic "env" {
        for_each = merge(local.oidc_env, {
          ENTERPRISEOPS_OIDC_JWKS_URL = var.oidc.jwks_url
          }, local.tool_model == null ? {} : {
          ENTERPRISEOPS_SUMMARY_PROVIDER = "vertex"
          ENTERPRISEOPS_SUMMARY_TARGET   = local.tool_target
        }, length(var.incident_runbooks) == 0 ? {} : { ENTERPRISEOPS_RUNBOOK_SOURCES = jsonencode(var.incident_runbooks) })

        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.api_secrets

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

  depends_on = [google_secret_manager_secret_iam_member.api]
}

resource "google_cloud_run_v2_service_iam_member" "api_dashboard_invoker" {
  name     = google_cloud_run_v2_service.api.name
  location = google_cloud_run_v2_service.api.location
  role     = "roles/run.invoker"
  member   = google_service_account.dashboard.member
}

resource "google_cloud_run_v2_service" "dashboard" {
  name                 = local.dashboard_name
  location             = var.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = false
  deletion_protection  = var.deletion_protection

  scaling {
    max_instance_count = 1
  }

  template {
    service_account                  = google_service_account.dashboard.email
    max_instance_request_concurrency = 8

    vpc_access {
      egress = "ALL_TRAFFIC"

      network_interfaces {
        subnetwork = data.google_compute_subnetwork.services.name
      }
    }

    containers {
      image = var.images.dashboard

      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }

      startup_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        timeout_seconds   = 2
        period_seconds    = 5
        failure_threshold = 6
      }

      dynamic "env" {
        for_each = merge(local.oidc_env, {
          ENTERPRISEOPS_WEB_ORIGIN             = local.review_origin
          ENTERPRISEOPS_API_URL                = google_cloud_run_v2_service.api.uri
          ENTERPRISEOPS_API_AUTH               = "cloud-run"
          ENTERPRISEOPS_OIDC_AUTHORIZATION_URL = var.oidc.authorization_url
          ENTERPRISEOPS_OIDC_TOKEN_URL         = var.oidc.token_url
        })

        content {
          name  = env.key
          value = env.value
        }
      }

      env {
        name = "ENTERPRISEOPS_OIDC_CLIENT_SECRET"
        value_source {
          secret_key_ref {
            secret  = var.secrets.oidc_client.secret
            version = var.secrets.oidc_client.version
          }
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = data.google_compute_subnetwork.services.private_ip_google_access
      error_message = "Enable Private Google Access on the dashboard subnet so requests to the internal API route through the VPC."
    }

    precondition {
      condition     = can(cidrhost(data.google_compute_subnetwork.services.ip_cidr_range, 63))
      error_message = "Use a subnet with a /26 or larger IPv4 range for Cloud Run Direct VPC egress."
    }
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.api_dashboard_invoker,
    google_secret_manager_secret_iam_member.dashboard,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "dashboard_invokers" {
  for_each = setunion(var.dashboard_invokers, var.dashboard_public ? ["allUsers"] : [])

  name     = google_cloud_run_v2_service.dashboard.name
  location = google_cloud_run_v2_service.dashboard.location
  role     = "roles/run.invoker"
  member   = each.key
}
