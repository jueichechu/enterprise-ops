variable "project_id" {
  description = "ID of the existing Google Cloud project."
  type        = string
}

variable "region" {
  description = "Region of both services and the existing subnet."
  type        = string
}

variable "subnet_name" {
  description = "Existing same-project subnet with Private Google Access enabled."
  type        = string
}

variable "name_prefix" {
  description = "Prefix for the Cloud Run services and their runtime service accounts."
  type        = string
  default     = "enterpriseops"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,18}[a-z0-9]$", var.name_prefix))
    error_message = "Use a lowercase prefix of 3 to 20 characters beginning with a letter and ending with a letter or digit."
  }
}

variable "images" {
  description = "Reviewed Artifact Registry image references, pinned by digest."
  type = object({
    dashboard = string
    api       = string
  })

  validation {
    condition = alltrue([
      for image in values(var.images) :
      can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/@: ]+/[^/@: ]+/[^@: ]+@sha256:[a-f0-9]{64}$", image))
    ])
    error_message = "Supply both images as Artifact Registry references with a sha256 digest."
  }
}

variable "oidc" {
  description = "Public metadata for the dashboard's confidential web sign-in client."
  type = object({
    issuer            = string
    client_id         = string
    authorization_url = string
    token_url         = string
    jwks_url          = string
  })

  validation {
    condition = length(trimspace(var.oidc.client_id)) > 0 && alltrue([
      for url in [var.oidc.issuer, var.oidc.authorization_url, var.oidc.token_url, var.oidc.jwks_url] :
      can(regex("^https://[a-zA-Z0-9.-]+(:[0-9]+)?(/[^?#[:space:]]*)?$", url))
    ])
    error_message = "Provide a client ID and HTTPS issuer, authorization, token and JWKS URLs."
  }
}

variable "secrets" {
  description = "Existing same-project Secret Manager IDs and numbered versions. Supply references only."
  nullable    = false
  type = object({
    oidc_client = object({ secret = string, version = string })
    approvals   = object({ secret = string, version = string })
    issuer      = object({ secret = string, version = string })
    proposals   = optional(object({ secret = string, version = string }))
  })

  validation {
    condition = (
      var.secrets.oidc_client != null && var.secrets.approvals != null && var.secrets.issuer != null &&
      alltrue([
        for ref in values(var.secrets) :
        can(regex("^[a-zA-Z0-9_-]{1,255}$", ref.secret)) && can(regex("^[1-9][0-9]*$", ref.version))
        if ref != null
      ])
    )
    error_message = "Supply the sign-in client, approvals and issuer secrets. Use same-project secret IDs and positive numeric versions."
  }

  validation {
    condition = length(distinct([for ref in values(var.secrets) : ref.secret if ref != null])) == length([
      for ref in values(var.secrets) : ref if ref != null
    ])
    error_message = "Use a separate secret for each database login and the dashboard's sign-in client."
  }
}

variable "dashboard_invokers" {
  description = "Named IAM principals that can invoke the dashboard while public access is off."
  type        = set(string)
  default     = []

  validation {
    condition = alltrue([
      for member in var.dashboard_invokers : can(regex("^(user|group|serviceAccount):[^@[:space:]]+@[^@[:space:]]+$", member))
    ])
    error_message = "Use user:, group:, or serviceAccount: principals with email addresses."
  }
}

variable "dashboard_public" {
  description = "Permit browser access to dashboard routes through Cloud Run. Application sign-in still protects assigned work."
  type        = bool
  default     = false
}

variable "deletion_protection" {
  description = "Protect both services from Terraform deletion. Disable for a disposable rehearsal with a planned teardown."
  type        = bool
  default     = true
}

variable "dashboard_proxy_port" {
  description = "Optional localhost port for an IAM-authenticated operator's dashboard proxy."
  type        = number
  default     = null
  validation {
    condition = var.dashboard_proxy_port == null ? true : (
      !var.dashboard_public && !contains(var.dashboard_invokers, "allUsers") &&
      !contains(var.dashboard_invokers, "allAuthenticatedUsers") &&
      floor(var.dashboard_proxy_port) == var.dashboard_proxy_port && var.dashboard_proxy_port >= 1 && var.dashboard_proxy_port <= 65535
    )
    error_message = "Use a valid localhost port and named dashboard invokers for the private proxy."
  }
}

variable "incident_runbooks" {
  description = "Run-scoped runbook bindings to versioned objects in controlled buckets."
  type = list(object({
    tenant_id = string, environment = string, incident_id = string, bucket = string, object_name = string
  }))
  default = []
}
