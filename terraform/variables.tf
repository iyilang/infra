variable "project_id" {
  description = "Existing Google Cloud project."
  type        = string
  nullable    = false
  default     = "iyi-lang"
  validation {
    condition     = var.project_id == "iyi-lang"
    error_message = "This root only manages the iyi-lang project."
  }
}

variable "region" {
  description = "Region for Cloud Run services and the image repository."
  type        = string
  nullable    = false
  default     = "us-central1"
}

variable "service_images" {
  description = "Published container images keyed by Cloud Run service or job name. Omitted or empty entries are not deployed."
  type        = map(string)
  nullable    = false
  default     = {}
}

variable "public_base_urls" {
  description = "Overrides of externally visible base URLs, keyed by site ID. Omitted entries use their Hosting URL."
  type        = map(string)
  nullable    = false
  default     = {}
  validation {
    condition = (
      length(setintersection(keys(var.public_base_urls), ["iyi-guides", "iyi-try"])) == 0 ||
      (lookup(var.public_base_urls, "iyi-guides", null) == "https://iyi-guides.web.app" &&
      lookup(var.public_base_urls, "iyi-try", null) == "https://iyi-try.web.app") ||
      (lookup(var.public_base_urls, "iyi-guides", null) == "https://guides.iyi.dev" &&
      lookup(var.public_base_urls, "iyi-try", null) == "https://try.iyi.dev")
    )
    error_message = "Try and Guides base URLs must both be omitted, both use Hosting origins, or both use permanent origins."
  }
}

variable "custom_domains_enabled" {
  description = "Add all custom Hosting domains to the committed per-site selection."
  type        = bool
  default     = false
}

variable "production_namespace_ready" {
  description = "Permit a production checksum signing-key secret after the permanent key name has been chosen."
  type        = bool
  default     = false
}

variable "production_sumdb_key_name" {
  description = "Permanent checksum signing-key name, selected before any production checkpoint is signed."
  type        = string
  default     = ""
  validation {
    condition     = !var.production_namespace_ready || length(trimspace(var.production_sumdb_key_name)) > 0
    error_message = "Choose the permanent production sumdb key name before enabling the production namespace."
  }
}

variable "enable_newsletter_resend" {
  description = "Expose the Resend key to the newsletter only after its secret has an enabled version."
  type        = bool
  default     = false
}
variable "try_accounts_ready" {
  description = "Enable Try and Guides only after the runtime accounts have been bootstrapped."
  type        = bool
  default     = false
}

variable "docs_accounts_ready" {
  description = "Enable Docs only after its runtime account has been bootstrapped."
  type        = bool
  nullable    = false
  default     = false
  validation {
    condition = try(
      (toset(keys(jsondecode(file("${path.module}/../deploy/docs.json")))) == toset(["public"]) ||
      toset(keys(jsondecode(file("${path.module}/../deploy/docs.json")))) == toset(["public", "pipeline", "on_demand"])) &&
      contains(["true", "false"], jsonencode(jsondecode(file("${path.module}/../deploy/docs.json")).public)) &&
      contains(["true", "false"], jsonencode(try(jsondecode(file("${path.module}/../deploy/docs.json")).on_demand, false))) &&
      contains(["off", "dark", "on"], try(jsondecode(file("${path.module}/../deploy/docs.json")).pipeline, "off")) &&
      (!jsondecode(file("${path.module}/../deploy/docs.json")).public || var.docs_accounts_ready) &&
      (try(jsondecode(file("${path.module}/../deploy/docs.json")).pipeline, "off") == "off" || var.docs_pipeline_ready) &&
      (try(jsondecode(file("${path.module}/../deploy/docs.json")).pipeline, "off") != "on" || jsondecode(file("${path.module}/../deploy/docs.json")).public) &&
      (!try(jsondecode(file("${path.module}/../deploy/docs.json")).on_demand, false) || try(jsondecode(file("${path.module}/../deploy/docs.json")).pipeline, "off") == "on"),
      false
    )
    error_message = "Docs rollout requires valid public, pipeline and on_demand flags, bootstrapped accounts, and a valid rollout sequence."
  }
}

variable "docs_pin_generation" {
  description = "Optional existing Docs generation to restore."
  type        = string
  nullable    = false
  default     = ""
  validation {
    condition     = var.docs_pin_generation == "" || (can(regex("^[A-Za-z0-9_+.-]+$", var.docs_pin_generation)) && !contains([".", ".."], var.docs_pin_generation))
    error_message = "A Docs generation pin must be empty or a valid generation name."
  }
}

variable "docs_pipeline_ready" {
  description = "Enable the Docs pipeline only after its identities and bucket are bootstrapped."
  type        = bool
  nullable    = false
  default     = false
}

variable "try_daily_runner_seconds" {
  description = "Try's daily runner-second budget; the front resets its counter at UTC midnight."
  type        = number
  default     = 36000
  validation {
    condition     = var.try_daily_runner_seconds > 0 && var.try_daily_runner_seconds <= 2147483647 && floor(var.try_daily_runner_seconds) == var.try_daily_runner_seconds
    error_message = "The Try daily runner budget must be a positive 32-bit integer."
  }
}
