provider "aws" {
  region = var.aws_region
}

data "aws_partition" "current" {}
data "aws_caller_identity" "current" {}

locals {
  artifact_digest = filesha256(var.artifact_zip)
  profile_names = {
    for name in keys(var.profile_artifacts) : name => "${var.image_name}-${trimprefix(name, "cipher-")}"
  }
  build_logs = [
    for name in concat([var.image_name], values(local.profile_names)) :
    "arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda-microvms/${name}"
  ]
}

resource "aws_s3_bucket" "artifacts" {
  bucket_prefix = "cipher-microvm-"
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_object" "runner" {
  bucket                 = aws_s3_bucket.artifacts.id
  key                    = "runners/${local.artifact_digest}.zip"
  source                 = var.artifact_zip
  source_hash            = local.artifact_digest
  server_side_encryption = "AES256"

  depends_on = [
    aws_s3_bucket_public_access_block.artifacts,
    aws_s3_bucket_ownership_controls.artifacts,
  ]

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_iam_role" "build" {
  name_prefix = "cipher-microvm-build-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "build" {
  name = "BuildCipherMicrovmImage"
  role = aws_iam_role.build.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = concat([aws_s3_object.runner.arn], [for artifact in aws_s3_object.profile : artifact.arn])
      },
      {
        Effect   = "Allow"
        Action   = "logs:CreateLogGroup"
        Resource = local.build_logs
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [for group in local.build_logs : "${group}:log-stream:*"]
      },
    ]
  })
}

resource "aws_lambdamicrovms_image" "cipher" {
  name                       = var.image_name
  base_image_arn             = "arn:${data.aws_partition.current.partition}:lambda:${var.aws_region}:aws:microvm-image:al2023-1"
  build_role_arn             = aws_iam_role.build.arn
  additional_os_capabilities = var.enable_runner_namespaces ? ["ALL"] : null

  code_artifact {
    uri = "s3://${aws_s3_bucket.artifacts.bucket}/${aws_s3_object.runner.key}"
  }

  depends_on = [aws_iam_role_policy.build]
}

resource "aws_iam_policy" "operator" {
  name_prefix = "cipher-microvm-operator-"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "lambda:CreateMicrovmAuthToken",
          "lambda:GetMicrovm",
          "lambda:RunMicrovm",
          "lambda:TerminateMicrovm",
        ]
        Resource = concat([aws_lambdamicrovms_image.cipher.arn], [for profile in aws_lambdamicrovms_image.profile : profile.arn])
      },
      {
        Effect   = "Allow"
        Action   = "lambda:PassNetworkConnector"
        Resource = "*"
        Condition = {
          StringEquals = { "aws:RequestedRegion" = var.aws_region }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "operator" {
  count      = var.operator_role_name == null ? 0 : 1
  role       = var.operator_role_name
  policy_arn = aws_iam_policy.operator.arn
}

resource "aws_s3_object" "profile" {
  for_each               = var.profile_artifacts
  bucket                 = aws_s3_bucket.artifacts.id
  key                    = "runners/${each.key}/${filesha256(each.value)}.zip"
  source                 = each.value
  source_hash            = filesha256(each.value)
  server_side_encryption = "AES256"

  depends_on = [
    aws_s3_bucket_public_access_block.artifacts,
    aws_s3_bucket_ownership_controls.artifacts,
  ]

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_lambdamicrovms_image" "profile" {
  for_each                   = var.profile_artifacts
  name                       = local.profile_names[each.key]
  base_image_arn             = "arn:${data.aws_partition.current.partition}:lambda:${var.aws_region}:aws:microvm-image:al2023-1"
  build_role_arn             = aws_iam_role.build.arn
  additional_os_capabilities = var.enable_runner_namespaces ? ["ALL"] : null

  code_artifact {
    uri = "s3://${aws_s3_bucket.artifacts.id}/${aws_s3_object.profile[each.key].key}"
  }

  depends_on = [aws_iam_role_policy.build]
}
