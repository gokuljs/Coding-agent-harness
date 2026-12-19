output "aws_region" {
  description = "Region for Cipher's Lambda MicroVM client."
  value       = var.aws_region
}

output "microvm_image_arn" {
  description = "ARN of the reusable Cipher MicroVM image."
  value       = aws_lambdamicrovms_image.cipher.arn
}

output "microvm_image_version" {
  description = "Active image version to pin in Cipher."
  value       = aws_lambdamicrovms_image.cipher.latest_active_image_version
}

output "operator_policy_arn" {
  description = "Policy for the existing AWS identity that runs Cipher."
  value       = aws_iam_policy.operator.arn
}

output "microvm_profiles" {
  description = "Profile names mapped to the exact image ARN and active version for operator review."
  value = merge(
    { cipher-base = {
      image   = aws_lambdamicrovms_image.cipher.arn
      version = aws_lambdamicrovms_image.cipher.latest_active_image_version
    } },
    { for name, image in aws_lambdamicrovms_image.profile : name => {
      image   = image.arn
      version = image.latest_active_image_version
    } },
  )
}
