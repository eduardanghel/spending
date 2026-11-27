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
