# Cipher MicroVM infrastructure

This configuration provisions a private bucket for the runner ZIP, its image build role, the reusable Lambda MicroVM image, and a policy for Cipher's AWS identity. Lambda uses the ZIP to build the image. Uploading a ZIP with different contents selects a new S3 object key.

Provide these values when you deploy from this directory.

- `aws_region` is a region where Lambda MicroVMs is available.
- `artifact_zip` is the absolute path to the locally built runner ZIP.
- `image_name` defaults to `cipher-microvm`.
- `operator_role_name` optionally attaches the generated policy to an existing IAM role. If omitted, attach the policy identified by `operator_policy_arn` to the AWS identity used by Cipher.

Build the runner ZIP from the repository root with `python3 sandbox/package.py /tmp/cipher-microvm.zip`. Pass that file to `artifact_zip` when you run Terraform.

After deployment, configure Cipher with the `aws_region`, `microvm_image_arn`, and `microvm_image_version` outputs. The operator policy scopes MicroVM actions to the image. AWS authorizes passing network connectors without resource-level scoping, so that statement is scoped to the launch region.

Set `CIPHER_MICROVM_REGION`, `CIPHER_MICROVM_IMAGE_ARN`, and `CIPHER_MICROVM_IMAGE_VERSION` from those outputs. Start Cipher with `./start.sh --execution microvm --workspace /path/to/project`. Type `/apply` to review the patch before applying it locally.

## Local verification

```sh
terraform init -backend=false
terraform fmt -check -recursive
terraform validate
terraform test
```

The test uses a mocked AWS provider and exercises the artifact key, private bucket, operator policy, and image outputs.

## Optional toolchains

Build the default ZIP for `artifact_zip` and any additional profiles needed. The CLI accepts `cipher-base`, `cipher-python`, `cipher-web`, `cipher-go`, `cipher-rust` and `cipher-fullstack`. Each image build runs its toolchain checks as the unprivileged `cipher` user. Web and fullstack builds require a working Chromium launch and screenshot.

```sh
python3 sandbox/package.py /tmp/cipher-base.zip --profile cipher-base
python3 sandbox/package.py /tmp/cipher-python.zip --profile cipher-python
```

Supply the additional ZIPs using the optional Terraform variable.

```hcl
artifact_zip = "/tmp/cipher-base.zip"
profile_artifacts = {
  cipher-python = "/tmp/cipher-python.zip"
}
```

The existing base resource and single-image outputs remain in place. Review the ARN and active version for each intended profile with `terraform output -json microvm_profiles`. Mocked Terraform tests cover the mapping and policy, while guest checks require actual image builds.

After reviewing the output, set `CIPHER_MICROVM_PROFILES` in the launching shell to the approved subset of the JSON map. Keep the values pinned. For example, after approving all the listed versions, run the following from this directory.

```sh
export CIPHER_MICROVM_PROFILES="$(terraform output -json microvm_profiles)"
```

Cipher reads manifests to choose an available language profile before launching the first tool. A mixed workspace needs `cipher-fullstack`. A workspace without known projects uses `cipher-base`. An approved fullstack image can also cover a missing individual profile. To choose a specific approved profile, set `CIPHER_MICROVM_PROFILE` in the shell.

Before uploading the workspace, Cipher checks the profile and available toolchains against the guest response. If the check fails, Cipher stops the guest. Existing users who keep the single image ARN and version can continue to use that configuration.
