#!/usr/bin/env bash
set -euo pipefail

arch=$1
version=$2
dist="$PWD/release-dist"
mkdir "$dist"
archive="$dist/linux-$arch.oci.tar"
builder="japka-rc-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
registry="$builder-registry"
cleanup() {
  docker rm -f "$registry" >/dev/null 2>&1 || true
  docker buildx rm "$builder" >/dev/null 2>&1 || true
}
trap cleanup EXIT
case "$arch:$(uname -m)" in amd64:x86_64 | arm64:aarch64) ;; *) exit 2 ;; esac
docker buildx create --name "$builder" --driver docker-container
docker buildx build --builder "$builder" --platform "linux/$arch" --provenance=false --sbom=false \
  --label "org.opencontainers.image.version=$version" \
  --label "org.opencontainers.image.revision=$CANDIDATE_SHA" \
  --output "type=oci,dest=$archive" -f deploy/Dockerfile .
digest=$(python3 deploy/release-evidence.py image "$archive" "$arch" "$version" | tee "$dist/image.json" | jq -er .manifest_digest)

# Pull the original OCI manifest by digest through a disposable loopback registry.
docker run --detach --name "$registry" -p 127.0.0.1::5000 registry:2
address=$(docker port "$registry" 5000/tcp)
curl --fail --silent --show-error --retry 8 --retry-connrefused "http://$address/v2/" >/dev/null
skopeo copy --preserve-digests --dest-tls-verify=false "oci-archive:$archive" "docker://$address/japka:candidate"
ref="$address/japka@$digest"
docker pull "$ref"
docker image inspect "$ref" | jq -e --arg ref "$ref" 'length == 1 and (.[0].RepoDigests | index($ref) != null)'
python3 checks/release_candidate.py --image "$ref" --version "$version" | tee "$dist/http.json"
