variable "aws_region" {
  description = "AWS region for the Lambda MicroVM image and build artifact."
  type        = string
}

variable "artifact_zip" {
  description = "Path to the locally built runner ZIP including its Dockerfile."
  type        = string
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
