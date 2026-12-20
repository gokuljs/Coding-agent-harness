variable "aws_region" {
  description = "AWS region for the Lambda MicroVM image and build artifact."
  type        = string
}

variable "artifact_zip" {
  description = "Path to the locally built runner ZIP including its Dockerfile."
  type        = string
}

variable "enable_runner_namespaces" {
  description = "Grant the trusted runner AWS's ALL OS capabilities option to create isolated task namespaces."
  type        = bool
  default     = false
}

variable "image_name" {
  description = "Name of the reusable Lambda MicroVM image."
  type        = string
  default     = "cipher-microvm"

  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,64}$", var.image_name))
    error_message = "Use 1 to 64 letters, digits, hyphens, or underscores."
  }
}

variable "operator_role_name" {
  description = "Optional existing IAM role on the Cipher host to attach the session policy to."
  type        = string
  default     = null
}

variable "profile_artifacts" {
  description = "Optional profile names mapped to locally built runner ZIPs. artifact_zip remains the base image."
  type        = map(string)
  default     = {}

  validation {
    condition = alltrue([
      for profile, path in var.profile_artifacts :
      contains(["cipher-python", "cipher-web", "cipher-go", "cipher-rust", "cipher-fullstack"], profile) &&
      length(trimspace(path)) > 0 && length(var.image_name) + length(trimprefix(profile, "cipher-")) < 64
    ])
    error_message = "Choose supported profiles, nonempty ZIP paths and an image name that fits the profile suffix."
  }
}
