variable "project_id" {
  description = "Existing Google Cloud project for the disposable rehearsal."
  type        = string
}

variable "region" {
  description = "Region shared by Cloud Run, the foundation and the build."
  type        = string
}

variable "run_name" {
  description = "Unique prefix for one rehearsal. Use a new prefix for each run."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,16}[a-z0-9]$", var.run_name))
    error_message = "Use a 6 to 18 character name starting with a lowercase letter and ending with a letter or digit."
  }
}

variable "database_admin_password" {
  description = "Temporary PostgreSQL administrator password. Supply privately at execution time."
  type        = string
  sensitive   = true
  ephemeral   = true
  nullable    = false

  validation {
    condition     = length(var.database_admin_password) >= 24
    error_message = "Use a randomly generated administrator password of at least 24 characters."
  }
}

variable "initializer_image" {
  description = "Digest-pinned API rehearsal-database image. Supply after publishing the image and adding the initial secret versions."
  type        = string
  default     = null

  validation {
    condition     = var.initializer_image == null || can(regex("@sha256:[a-f0-9]{64}$", var.initializer_image))
    error_message = "Pin the database initializer image by digest."
  }
}

variable "incident_rehearsal" {
  description = "Prepare the private two-case incident rehearsal and its checkpoint database."
  type        = bool
  default     = false
}
