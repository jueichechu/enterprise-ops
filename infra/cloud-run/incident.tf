variable "incident_runtime" {
  description = "Optional private supervisor and incident specialist, with existing secret versions."
  type = object({
    invokers         = optional(set(string), [])
    supervisor_image = string
    specialist_image = string
    service_key      = object({ secret = string, version = string })
    checkpoint_dsn   = object({ secret = string, version = string })
  })
  default = null

  validation {
    condition = var.incident_runtime == null ? true : alltrue([
      for member in var.incident_runtime.invokers : can(regex("^serviceAccount:[^@ ]+@[^@ ]+\\.gserviceaccount\\.com$", member))
    ])
    error_message = "Grant supervisor invocation only to named service accounts."
  }
  validation {
    condition = var.incident_runtime == null ? true : alltrue([
      for image in [var.incident_runtime.supervisor_image, var.incident_runtime.specialist_image] :
      can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/@: ]+/[^/@: ]+/[^@: ]+@sha256:[a-f0-9]{64}$", image))
    ])
    error_message = "Pin both runtime images to Artifact Registry digests."
  }
  validation {
    condition = var.incident_runtime == null ? true : (
      alltrue([for ref in [var.incident_runtime.service_key, var.incident_runtime.checkpoint_dsn] :
        can(regex("^[A-Za-z0-9_-]{1,255}$", ref.secret)) && can(regex("^[1-9][0-9]*$", ref.version))
      ]) && var.incident_runtime.service_key.secret != var.incident_runtime.checkpoint_dsn.secret &&
      alltrue([for ref in values(var.secrets) :
        !contains([var.incident_runtime.service_key.secret, var.incident_runtime.checkpoint_dsn.secret], ref.secret)
        if ref != null
      ])
    )
    error_message = "Use distinct runtime secret IDs and numbered versions."
  }
}

module "specialist" {
  count               = var.incident_runtime == null ? 0 : 1
  source              = "./modules/private-runtime"
  name                = "${var.name_prefix}-incident"
  region              = var.region
  subnet              = data.google_compute_subnetwork.services.name
  image               = var.incident_runtime.specialist_image
  deletion_protection = var.deletion_protection
  env = {
    ENTERPRISEOPS_API_URL      = google_cloud_run_v2_service.api.uri
    ENTERPRISEOPS_RUNTIME_AUTH = "cloud-run"
  }
  secrets = {
    ENTERPRISEOPS_SPECIALIST_KEY          = var.incident_runtime.service_key
    ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN = var.incident_runtime.checkpoint_dsn
  }
}

module "supervisor" {
  count               = var.incident_runtime == null ? 0 : 1
  source              = "./modules/private-runtime"
  name                = "${var.name_prefix}-sup"
  region              = var.region
  subnet              = data.google_compute_subnetwork.services.name
  image               = var.incident_runtime.supervisor_image
  deletion_protection = var.deletion_protection
  env = {
    ENTERPRISEOPS_API_URL        = google_cloud_run_v2_service.api.uri
    ENTERPRISEOPS_SPECIALIST_URL = module.specialist[0].uri
    ENTERPRISEOPS_RUNTIME_AUTH   = "cloud-run"
  }
  secrets = { ENTERPRISEOPS_SPECIALIST_KEY = var.incident_runtime.service_key }
}

resource "google_cloud_run_v2_service_iam_member" "runtime_api_invokers" {
  for_each = var.incident_runtime == null ? toset([]) : toset(["supervisor", "specialist"])
  location = var.region
  name     = google_cloud_run_v2_service.api.name
  role     = "roles/run.invoker"
  member   = each.key == "supervisor" ? module.supervisor[0].member : module.specialist[0].member
}

resource "google_cloud_run_v2_service_iam_member" "specialist_invoker" {
  count    = var.incident_runtime == null ? 0 : 1
  location = var.region
  name     = module.specialist[0].name
  member   = module.supervisor[0].member
  role     = "roles/run.invoker"
}

output "supervisor_uri" { value = one(module.supervisor[*].uri) }

resource "google_cloud_run_v2_service_iam_member" "supervisor_invoker" {
  for_each = var.incident_runtime == null ? toset([]) : var.incident_runtime.invokers
  location = var.region
  name     = module.supervisor[0].name
  member   = each.key
  role     = "roles/run.invoker"
}
