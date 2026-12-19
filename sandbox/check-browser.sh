#!/bin/sh
# Smoke test a built candidate under the same account as application checks.
set -eu
docker run --pull=never --rm --network none --user cipher --entrypoint python3.12 \
    "${1:?Provide the candidate MicroVM image name}" -m coding_agent.feedback.providers.browser_probe
