#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<EOF
Usage: ${0##*/} <acr-name> [tag]

Build Guardette for linux/amd64, smoke-test its health endpoint locally, push it
to Azure Container Registry, and verify the published AMD64 manifest.

Arguments:
  acr-name  Registry name without .azurecr.io (5-50 lowercase letters or digits).
  tag       Image tag. Defaults to latest; prefer a versioned tag for shared images.

Requirements:
  - Generate .guardette/policy.yml first. It is baked into the image, so anyone
    who can pull the image can read the policy.
  - Install Docker with Buildx and the Azure CLI.
  - Sign in with az login, select the intended subscription, and have AcrPush
    rights on the registry.

This script does not deploy to Azure Container Apps.

Example:
  ${0##*/} myregistry 0.1.0
EOF
}

fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }

if [[ $# -eq 1 && ( "$1" == "-h" || "$1" == "--help" ) ]]; then
  usage
  exit 0
fi
if [[ $# -lt 1 || $# -gt 2 ]]; then
  usage >&2
  exit 2
fi

acr=$1
tag=${2-latest}
[[ "$acr" =~ ^[a-z0-9]{5,50}$ ]] || fail "Pass the ACR name without .azurecr.io (5-50 lowercase letters or digits)."
[[ "$tag" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]] || fail "Invalid Docker image tag: $tag"
image="${acr}.azurecr.io/guardette:${tag}"
platform=linux/amd64

cd "$(dirname "${BASH_SOURCE[0]}")/.."
[[ -s .guardette/policy.yml ]] || fail "Generate .guardette/policy.yml before building (see the README)."
for cli in az docker; do
  command -v "$cli" >/dev/null || fail "Install $cli before running this script."
done

step "Check active Azure subscription"
az account show --query name --output tsv || fail "Run az login and select the intended subscription."

if ! docker info >/dev/null 2>&1; then
  if [[ "$(uname -s)" == Darwin ]]; then
    step "Start Docker Desktop"
    docker desktop start --timeout 120
  fi
  docker info >/dev/null || fail "Docker is not running or the current Docker context is unavailable."
fi

step "Build Guardette for $platform"
docker buildx build --platform "$platform" --provenance=mode=min --load -t guardette:amd64 -f Dockerfile .
actual_platform=$(docker image inspect guardette:amd64 --format '{{.Os}}/{{.Architecture}}')
[[ "$actual_platform" == "$platform" ]] || fail "Expected $platform, built $actual_platform."

step "Check application health with a temporary secret"
docker run --rm -i --platform "$platform" --network none --entrypoint python guardette:amd64 - <<'PY'
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request

env = dict(os.environ, CLIENT_SECRET=secrets.token_urlsafe(32))
with subprocess.Popen(
    ["uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"], env=env
) as server:
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if server.poll() is not None:
                raise SystemExit(f"Application exited with status {server.returncode}.")
            try:
                with urllib.request.urlopen("http://127.0.0.1:8000/_guardette/health", timeout=2) as response:
                    if response.status == 200:
                        print("Health check passed (HTTP 200).")
                        break
            except urllib.error.URLError:
                pass
            time.sleep(0.5)
        else:
            raise SystemExit("Application health check did not pass within 30 seconds.")
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
PY

step "Tag and push $image"
docker tag guardette:amd64 "$image"
az acr login --name "$acr"
docker push "$image"

step "Verify published image"
manifest=$(docker buildx imagetools inspect "$image")
printf '%s\n' "$manifest"
grep -Eq '^[[:space:]]*Platform:[[:space:]]+linux/amd64[[:space:]]*$' <<<"$manifest" \
  || fail "The published image does not list a $platform manifest."
printf '\nPublished: %s\n' "$image"
