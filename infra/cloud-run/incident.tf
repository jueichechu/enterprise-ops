variable "incident_runtime" {
  description = "Optional private supervisor and incident specialist, with existing secret versions."
  type = object({
    invokers         = optional(set(string), [])
    trace_to_logs    = optional(bool, false)
    tool_model       = optional(object({ location = string, id = string }))
    supervisor_image = string
    specialist_image = string
    service_key      = object({ secret = string, version = string })
    checkpoint_dsn   = object({ secret = string, version = string })
  })
  default = null

  validation {
    condition = try(var.incident_runtime.tool_model, null) == null ? true : (
      contains([var.region, "global"], var.incident_runtime.tool_model.location) &&
      can(regex("^gemini-[a-z0-9.-]+$", var.incident_runtime.tool_model.id))
    )
    error_message = "Select a Gemini model in the deployment region or explicitly select global."
  }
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

locals {
  tool_model = try(var.incident_runtime.tool_model, null)
  tool_target = local.tool_model == null ? null : format("projects/%s/locations/%s/publishers/google/models/%s",
  var.project_id, local.tool_model.location, local.tool_model.id)
}

resource "google_project_iam_custom_role" "tool_inference" {
  count       = local.tool_model == null ? 0 : 1
  project     = var.project_id
  role_id     = "${replace(var.name_prefix, "-", "_")}_tool_predict"
  title       = "Incident tool selection"
  permissions = ["aiplatform.endpoints.predict"]
}

resource "google_project_iam_member" "api_tool_inference" {
  count   = local.tool_model == null ? 0 : 1
  project = var.project_id
  role    = google_project_iam_custom_role.tool_inference[0].name
  member  = google_service_account.api.member
}

module "specialist" {
  count               = var.incident_runtime == null ? 0 : 1
  source              = "./modules/private-runtime"
  name                = "${var.name_prefix}-incident"
  region              = var.region
  subnet              = data.google_compute_subnetwork.services.name
  image               = var.incident_runtime.specialist_image
  deletion_protection = var.deletion_protection
  env = merge({
    ENTERPRISEOPS_API_URL      = google_cloud_run_v2_service.api.uri
    ENTERPRISEOPS_RUNTIME_AUTH = "cloud-run"
    }, local.tool_model == null ? {} : { ENTERPRISEOPS_INCIDENT_TOOL_CHOICE = "1" },
  var.incident_runtime.trace_to_logs ? { ENTERPRISEOPS_TRACE_STDOUT = "1" } : {})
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
  env = merge({
    ENTERPRISEOPS_API_URL        = google_cloud_run_v2_service.api.uri
    ENTERPRISEOPS_SPECIALIST_URL = module.specialist[0].uri
    ENTERPRISEOPS_RUNTIME_AUTH   = "cloud-run"
  }, var.incident_runtime.trace_to_logs ? { ENTERPRISEOPS_TRACE_STDOUT = "1" } : {})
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
