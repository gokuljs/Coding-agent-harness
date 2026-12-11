provider "aws" {
  region = var.aws_region
}

data "aws_partition" "current" {}
data "aws_caller_identity" "current" {}

locals {
  artifact_digest = filesha256(var.artifact_zip)
  build_log_group = "/aws/lambda-microvms/${var.image_name}"
  build_logs_arn  = "arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:${local.build_log_group}"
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
        Resource = aws_s3_object.runner.arn
      },
      {
        Effect   = "Allow"
        Action   = "logs:CreateLogGroup"
        Resource = local.build_logs_arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${local.build_logs_arn}:log-stream:*"
      },
    ]
  })
}

resource "aws_lambdamicrovms_image" "cipher" {
  name           = var.image_name
  base_image_arn = "arn:${data.aws_partition.current.partition}:lambda:${var.aws_region}:aws:microvm-image:al2023-1"
  build_role_arn = aws_iam_role.build.arn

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
        Resource = aws_lambdamicrovms_image.cipher.arn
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
