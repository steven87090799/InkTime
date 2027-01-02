#!/usr/bin/env bash
# Check the immutable children that GHCR will serve, including a resumed release.
set -euo pipefail
: "${IMAGE_NAME:?}" "${IMAGE_DIGEST:?}" "${RELEASE_COMMIT:?}" "${RUNNER_TEMP:?}"
[[ "$IMAGE_DIGEST" =~ ^sha256:[a-f0-9]{64}$ ]]
trivy=aquasec/trivy:0.60.0@sha256:fea0d6b47bdf422f7b6ffea05db2f34e4eb2be5eca20c9fd461db9c1abd49cc7
out="$RUNNER_TEMP/release-platforms"
mkdir -p "$out" "$RUNNER_TEMP/release-photos" "$RUNNER_TEMP/trivy-db"
docker buildx imagetools inspect "$IMAGE_NAME@$IMAGE_DIGEST" --raw > "$out/index.json"
python scripts/ci/validate_trivy_exceptions.py
container=
cleanup() {
  if [[ -n "$container" ]]; then docker rm -f "$container" >/dev/null; fi
}
trap cleanup EXIT
for arch in amd64 arm64; do
  digest=$(jq -er --arg arch "$arch" '
    [.manifests[] | select(.platform.os=="linux" and .platform.architecture==$arch)]
    | if length==1 then .[0].digest else error("missing or duplicate platform") end' "$out/index.json")
  [[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]
  ref="$IMAGE_NAME@$digest"
  docker pull --platform "linux/$arch" "$ref"
  docker image inspect "$ref" > "$out/$arch.json"
  jq -e --arg arch "$arch" --arg revision "$RELEASE_COMMIT" '
    .[0] | .Architecture==$arch and .Os=="linux" and
    .Config.Labels["org.opencontainers.image.revision"]==$revision' "$out/$arch.json"
  id=$(jq -er '.[0].Id' "$out/$arch.json")
  container=$(docker run -d --platform "linux/$arch" --network none --health-interval=5s \
    --health-retries=12 --health-timeout=15s -v "$RUNNER_TEMP/release-photos:/photos:ro" "$ref")
  for attempt in {1..60}; do
    state=$(docker inspect --format '{{.State.Status}}:{{.State.Health.Status}}' "$container")
    [[ "$state" == running:starting ]] || break
    sleep 3
  done
  [[ "$state" == running:healthy ]]
  docker inspect --format '{{json .State.Health}}' "$container" > "$out/$arch-health.json"
  cleanup
  container=
  scan() {
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
      -v "$out:/reports" -v "$RUNNER_TEMP/trivy-db:/root/.cache/trivy" \
      -v "$PWD/.trivyignore:/trivyignore:ro" "$trivy" image \
      --format json --list-all-pkgs --ignorefile /trivyignore --severity HIGH,CRITICAL \
      --exit-code 1 "$@" "$id"
  }
  if ! scan --db-repository ghcr.io/aquasecurity/trivy-db:2,public.ecr.aws/aquasecurity/trivy-db:2 \
      --output "/reports/$arch-raw.json"; then
    python scripts/ci/debian_fixed_vex.py "$out/$arch-raw.json" "$out/$arch.vex.json" --image-id "$id"
    scan --skip-db-update --skip-java-db-update --show-suppressed \
      --vex "/reports/$arch.vex.json" --output "/reports/$arch-reviewed.json"
  fi
  echo "Verified linux/$arch $digest from $IMAGE_DIGEST" >> "$GITHUB_STEP_SUMMARY"
done
