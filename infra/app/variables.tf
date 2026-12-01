variable "project_id" { type = string }
variable "env" { type = string }
variable "region" {
  type    = string
  default = "europe-west2"
}
variable "image" {
  type        = string
  description = "Container image for the API and jobs. CI passes it; never commit a value."
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}
variable "admin_members" {
  type        = list(string)
  description = "IAM members (user:you@example.com) who may open the admin through IAP. Empty admits nobody."
  default     = []
  validation {
    condition     = alltrue([for m in var.admin_members : startswith(m, "user:")])
    error_message = "Each admin member must start with \"user:\"."
  }
}

variable "banksync_requests_per_minute" {
  type        = number
  description = "How many BankSync requests a sync may make per minute. The limit is per workspace, so staging stays below prod."
  validation {
    condition     = var.banksync_requests_per_minute >= 1 && var.banksync_requests_per_minute <= 30
    error_message = "banksync_requests_per_minute must be between 1 and 30."
  }
}

variable "time_zone" {
  type        = string
  default     = "Europe/London"
  description = "IANA time zone Eddie lives in. Sets the app's local day and the scheduler's clock, so a move is a variable change, not a code change."
}

variable "valuation_reminder_day" {
  type        = number
  default     = 1
  description = "Day of the month (1 to 28) manual valuations start being chased."
  validation {
    condition     = var.valuation_reminder_day == floor(var.valuation_reminder_day) && var.valuation_reminder_day >= 1 && var.valuation_reminder_day <= 28
    error_message = "valuation_reminder_day must be a whole number from 1 to 28."
  }
}

variable "large_transaction_minor" {
  type        = number
  default     = 25000
  description = "Smallest new spend, in minor units of the reporting currency, that raises a large-transaction alert."
  validation {
    condition     = var.large_transaction_minor == floor(var.large_transaction_minor) && var.large_transaction_minor >= 1
    error_message = "large_transaction_minor must be a whole number of at least 1."
  }
}

variable "reporting_currency" {
  type        = string
  default     = "GBP"
  description = "ISO 4217 code that totals and net worth are reported in."
  validation {
    condition     = can(regex("^[A-Z]{3}$", var.reporting_currency))
    error_message = "reporting_currency must be an ISO 4217 code such as GBP."
  }
}

variable "apple_audiences" {
  type        = string
  default     = ""
  description = "Comma-separated bundle ids Sign in with Apple tokens may be issued for. Empty refuses every sign-in."
}

variable "apple_allowed_subs" {
  type        = string
  default     = ""
  description = "Comma-separated Apple user ids (sub) allowed to sign in. Empty refuses every sign-in."
}

variable "apns_key_id" {
  type        = string
  default     = ""
  description = "Key id of the APNs auth key (.p8). Empty turns push delivery off."
}

variable "apns_team_id" {
  type        = string
  default     = ""
  description = "Apple developer team id, the issuer of the APNs provider token. Empty turns push delivery off."
}

variable "apns_topic" {
  type        = string
  default     = ""
  description = "Bundle id of the iOS app for this environment, sent as apns-topic. Empty turns push delivery off."
}

variable "categoriser_model" {
  type        = string
  default     = "gemini-3.1-flash-lite"
  description = "Vertex AI Gemini model that categorises rows the rules did not catch."
}

variable "categoriser_location" {
  type        = string
  default     = "eu"
  description = "Vertex AI location the categoriser calls, kept in the EU for data residency."
}

variable "admin_extra_hosts" {
  type        = list(string)
  default     = []
  description = "Hosts the admin answers on besides admin-<project number>.<region>.run.app, such as its older *.a.run.app URL, which Terraform can't work out."
}

variable "api_extra_hosts" {
  type        = list(string)
  default     = []
  description = "Hosts the api answers on besides api-<project number>.<region>.run.app, such as its older *.a.run.app URL, which Terraform can't work out. /health answers on any host."
}
