# Cipher MicroVM infrastructure

## Configure AWS in the terminal

Open `/sandbox` from chat or choose AWS during first launch. Cipher checks shell settings, saved image versions and local Terraform outputs first. If none supply an image, it checks the selected AWS account and region for `cipher-microvm` and the named toolchain images. Choose **Change AWS profile or region** to look elsewhere.

- **Trust and use existing sandbox** saves the displayed image ARN and active version. Check the account and region before confirming. With multiple images, choose **Review existing images** to inspect the available toolchains. **Review AWS deployment** reopens a previously configured deployment.
- **Create new sandbox** appears after a successful lookup finds no matching images. Cipher checks again before planning. Review the Terraform plan, charges and guest privileges. Press **a**, then **Enter** to apply. **Esc** cancels review. Keep the private Terraform state directory shown on screen for future updates or cleanup.
- **Retry AWS lookup** appears if Cipher cannot verify the account or list images. Check your sign-in, region and permission to list Lambda MicroVM images. If your operator role only allows running guests, or your image has a custom name, use **Enter an image manually** with its ARN and numeric version.

Shell image settings take precedence over private settings. The checkout's `.env` cannot select a trusted AWS image. After `/reset`, an existing AWS image remains deployed and can be found again in its original account and region.

Selecting an image leaves project uploads off until you grant permission. Cipher checks the grant again before sending files. Linked sessions share that project permission for the approved destination. Each session uses its own guest. Unattended runs require an existing grant.

Use **Revoke project uploads** to block new uploads across destinations. Files already sent stay in their guests. Cipher saves pending proposals locally for review with `/apply`. Resuming a conversation cannot restore other files from an expired guest.

## Deploy with the Terraform CLI

This configuration provisions a private bucket for the runner ZIP, its image build role, the reusable Lambda MicroVM image, and a policy for Cipher's AWS identity. Lambda uses the ZIP to build the image. Uploading a ZIP with different contents selects a new S3 object key.

Provide these values when you deploy from this directory.

- `aws_region` is a region where Lambda MicroVMs is available.
- `artifact_zip` is the absolute path to the locally built runner ZIP.
- `image_name` defaults to `cipher-microvm`.
- `operator_role_name` optionally attaches the generated policy to an existing IAM role. If omitted, attach the policy identified by `operator_policy_arn` to the AWS identity used by Cipher.

Build the runner ZIP from the repository root with `python3 sandbox/package.py /tmp/cipher-microvm.zip`. Pass that file to `artifact_zip` when you run Terraform.

After deployment, configure Cipher with the `aws_region`, `microvm_image_arn`, and `microvm_image_version` outputs. The operator policy scopes MicroVM actions to the image. AWS authorizes passing network connectors without resource-level scoping, so that statement is scoped to the launch region.

Set `CIPHER_MICROVM_REGION`, `CIPHER_MICROVM_IMAGE_ARN`, and `CIPHER_MICROVM_IMAGE_VERSION` from those outputs. Start Cipher with `./start.sh --execution microvm --workspace /path/to/project`. Eligible changes apply automatically under the [publication rules](../../APPROVALS.md#what-reaches-your-folder). Type `/apply` to review a pending patch.

## Isolated guest commands

Pin `CIPHER_MICROVM_IMAGE_ARN` and its numeric `CIPHER_MICROVM_IMAGE_VERSION` in the launching shell, approve the deployment in `/sandbox`, or use the approved profiles below. Cipher ignores image pins in a project `.env`.

For a freshly built, reviewed runner, set `enable_runner_namespaces = true` in your Terraform inputs and pin the resulting image versions on the host. This opt-in applies to all configured profiles. The [AWS provider](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/lambdamicrovms_image) offers only the `ALL` additional OS capabilities option. It gives the trusted runner broad privileges inside the guest, so a compromised runner could control the guest. The default is off. Keep project code and credentials out of the image build.

The runner creates a loopback-only network for tasks. Each command receives private process and mount namespaces and runs under the unprivileged `cipher` account with a restricted filesystem and privilege escalation disabled. On Landlock ABI 3 and newer, Landlock controls file truncation directly. On ABI 2, the runner also makes the command's mount tree read-only with `mount_setattr`, leaving only the project and scratch home writable. Startup checks that an outside file cannot be read or truncated and that a project file can be written but cannot be deleted. A failed check blocks commands.

An existing image can start successfully and still lack command isolation. If Cipher reports that the image did not report isolation, rebuild with the current runner and `enable_runner_namespaces = true`. Select the new version in `/sandbox` or update the launching shell's image version. Start a new session and approve uploads for that version before using the unattended CLI.

The guest package mirror permits read-only requests to npm, PyPI, crates.io and the Go module proxy. Additional registries can be configured in the account owner's `~/.config/cipher/registries.toml` outside the workspace with file mode `0600`. Only HTTPS origins are accepted. Supply private mirror paths to guest package managers as `$CIPHER_PACKAGE_MIRROR` followed by the registry hostname and package path. Authentication, uploads, redirects to other hosts outside the approved registries and responses over 64 MiB are unavailable.

```toml
[registries]
npm = ["https://registry.example.org"]
pypi = []
crates = []
go = []
```

## Local verification

```sh
terraform init -backend=false
terraform fmt -check -recursive
terraform validate
terraform test
```

The test uses a mocked AWS provider and exercises the artifact key, private bucket, operator policy, and image outputs.

### Optional package and Linux checks

From the repository root, test the package mirror with local `npm` and `python3 -m pip`. The test generates two packages in memory and serves them on loopback. It uses a temporary home and project directory.

```sh
CIPHER_PACKAGE_SMOKE=1 .venv/bin/python -m unittest discover -s tests -p test_microvm_linux.py -k PackageSmokeTests
```

To check the actual process boundary, use a disposable Linux x86-64 or arm64 VM with outbound networking disabled and a reviewed copy of Cipher. Run only in a guest where it is safe to execute the test and runner as root. Use a dedicated unprivileged `cipher` account. Prepare the project virtual environment with a system Python 3.12 under `/usr` and install `iproute` (or `iproute2`), `util-linux`, `libseccomp.so.2`, Bash, Node, npm and Python with pip. The VM needs network, mount and PID namespace support and Landlock ABI 2 or newer.

From a root shell in that disposable VM, run the following check. It binds only to loopback and mocks every upstream registry. The test uses a fresh temporary workspace and home. It checks protection of a neighboring file, deletion restrictions, network separation, package installs, and cleanup of a development server that starts a detached child.

```sh
CIPHER_MICROVM_SMOKE=1 .venv/bin/python -m unittest discover -s tests -p test_microvm_linux.py -k LinuxGuestTests -v
```

The npm fixture installs into the generated `node_modules` tree without modifying lockfiles. The pip fixture uses a target under the temporary guest home. Commands that replace workspace files by removing them first can fail under the deletion policy. Use an explicit reviewed edit to replace the file.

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
