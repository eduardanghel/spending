variable "project_id" { type = string }
variable "env" {
  type = string
  validation {
    condition     = contains(["staging", "prod"], var.env)
    error_message = "env must be staging or prod"
  }
}
variable "region" {
  type    = string
  default = "europe-west2"
}
variable "state_bucket" { type = string }
variable "github_repository_id" { type = string }
variable "github_owner_user_id" { type = string }
variable "staging_project_id" {
  type    = string
  default = ""
}
