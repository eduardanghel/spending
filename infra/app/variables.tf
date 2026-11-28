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
