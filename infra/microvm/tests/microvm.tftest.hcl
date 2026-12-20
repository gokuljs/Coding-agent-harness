mock_provider "aws" {}

run "private_image_and_operator_permissions" {
  command = plan

  variables {
    aws_region   = "us-east-1"
    artifact_zip = "tests/fixture.txt"
  }

  override_data {
    override_during = plan
    target          = data.aws_partition.current
    values = {
      partition = "aws"
    }
  }

  override_resource {
    override_during = plan
    target          = aws_s3_bucket.artifacts
    values = {
      id     = "cipher-microvm-test"
      bucket = "cipher-microvm-test"
      arn    = "arn:aws:s3:::cipher-microvm-test"
    }
  }

  override_resource {
    override_during = plan
    target          = aws_s3_object.runner
    values = {
      arn = "arn:aws:s3:::cipher-microvm-test/runners/test.zip"
    }
  }

  override_resource {
    override_during = plan
    target          = aws_lambdamicrovms_image.cipher
    values = {
      arn                         = "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher-microvm"
      latest_active_image_version = "1.0"
    }
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.artifacts.block_public_acls &&
      aws_s3_bucket_public_access_block.artifacts.block_public_policy &&
      aws_s3_bucket_public_access_block.artifacts.ignore_public_acls &&
      aws_s3_bucket_public_access_block.artifacts.restrict_public_buckets
    )
    error_message = "The runner bucket must block all public access."
  }

  assert {
    condition     = aws_s3_object.runner.key == "runners/${filesha256(var.artifact_zip)}.zip"
    error_message = "Changing the runner ZIP must give it a new artifact key."
  }

  assert {
    condition     = tolist(aws_lambdamicrovms_image.cipher.code_artifact)[0].uri == "s3://cipher-microvm-test/${aws_s3_object.runner.key}"
    error_message = "The image must be built from the uploaded version of the runner."
  }

  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_policy.operator.policy).Statement :
      statement.Resource != "*" || statement.Action == "lambda:PassNetworkConnector"
    ])
    error_message = "Only PassNetworkConnector may use a wildcard AWS resource."
  }

  assert {
    condition     = output.microvm_image_version == "1.0" && output.aws_region == "us-east-1"
    error_message = "Cipher must receive the active image version and launch region."
  }
  assert {
    condition     = try(length(aws_lambdamicrovms_image.cipher.additional_os_capabilities), 0) == 0
    error_message = "Existing deployments must not silently gain OS capabilities."
  }
}

run "additional_profiles_are_versioned_and_scoped" {
  command = plan

  variables {
    aws_region               = "us-east-1"
    artifact_zip             = "tests/fixture.txt"
    profile_artifacts        = { cipher-python = "tests/fixture.txt" }
    enable_runner_namespaces = true
  }

  override_data {
    override_during = plan
    target          = data.aws_partition.current
    values          = { partition = "aws" }
  }

  override_resource {
    override_during = plan
    target          = aws_s3_bucket.artifacts
    values          = { id = "cipher-test" }
  }

  override_resource {
    override_during = plan
    target          = aws_lambdamicrovms_image.cipher
    values = {
      arn                         = "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher"
      latest_active_image_version = "1.0"
    }
  }

  override_resource {
    override_during = plan
    target          = aws_lambdamicrovms_image.profile["cipher-python"]
    values = {
      arn                         = "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher-python"
      latest_active_image_version = "2.0"
    }
  }

  assert {
    condition = (
      contains(aws_lambdamicrovms_image.cipher.additional_os_capabilities, "ALL") &&
      contains(aws_lambdamicrovms_image.profile["cipher-python"].additional_os_capabilities, "ALL")
    )
    error_message = "Opting in must enable namespace setup in base and profile images."
  }

  assert {
    condition = (
      output.microvm_profiles["cipher-base"].version == "1.0" &&
      output.microvm_profiles["cipher-python"].version == "2.0" &&
      length(output.microvm_profiles) == 2
    )
    error_message = "Only selected images and their active versions should be advertised."
  }

  assert {
    condition = (
      contains(jsondecode(aws_iam_policy.operator.policy).Statement[0].Resource, output.microvm_profiles["cipher-python"].image) &&
      tolist(aws_lambdamicrovms_image.profile["cipher-python"].code_artifact)[0].uri == "s3://cipher-test/runners/cipher-python/${filesha256(var.artifact_zip)}.zip"
    )
    error_message = "The profile must use its content-addressed ZIP and receive operator access."
  }
}

run "reject_unknown_profiles" {
  command = plan
  variables {
    aws_region        = "us-east-1"
    artifact_zip      = "tests/fixture.txt"
    profile_artifacts = { other = "tests/fixture.txt" }
  }
  expect_failures = [var.profile_artifacts]
}
