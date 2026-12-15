#!/usr/bin/env bash
# Get the Docker sandbox image. Only needed for the Docker backend;
# bubblewrap (the default when Docker isn't running) needs no image.
#
#   bash scripts/build_sandbox.sh          build it here from sandbox/Dockerfile
#   bash scripts/build_sandbox.sh --pull   download the published one from GitHub's registry instead
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE="${BULKHEAD_AGENT_SANDBOX_IMAGE:-bulkhead-agent-sandbox:latest}"
PUBLISHED="${BULKHEAD_AGENT_SANDBOX_PUBLISHED:-ghcr.io/pranjaltripathi684-wq/bulkhead-agent-sandbox:latest}"

if [ "${1:-}" = "--pull" ]; then
  docker pull "$PUBLISHED"
  docker tag "$PUBLISHED" "$IMAGE"
  echo "Pulled $PUBLISHED as $IMAGE."
else
  docker build -t "$IMAGE" sandbox/
  echo "Built $IMAGE."
fi
echo "Check it with: bulkhead-agent selftest --sandbox docker"
