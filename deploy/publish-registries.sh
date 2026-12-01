#!/usr/bin/env bash
set -euo pipefail

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

# The release workflow serializes calls and gates promote on the published GitHub release.
[[ $# == 2 && ( $1 == publish || $1 == promote ) ]] ||
  die "Usage: $0 {publish|promote} VERIFIED_DIST"
phase=$1
dist=$(cd -- "$2" && pwd -P)
: "${IMAGE:?Set the GHCR repository}"
: "${GITHUB_ACTOR:?Set the GitHub registry login}"
github_token=${GH_TOKEN:-${GITHUB_TOKEN:?Set GH_TOKEN or GITHUB_TOKEN}}
: "${RELEASE_TAG:?Set the verified release tag}"
: "${CANDIDATE_SHA:?Set the verified commit SHA}"
: "${AMD64_DIGEST:?Set the verified AMD64 manifest digest}"
: "${ARM64_DIGEST:?Set the verified ARM64 manifest digest}"
: "${DOCKERHUB_USERNAME:?Set the Docker Hub login}"
: "${DOCKERHUB_NAMESPACE:?Set the Docker Hub destination namespace}"
: "${DOCKERHUB_TOKEN:?Set the Docker Hub token}"
publish_crate_requested=${PUBLISH_CRATE:-true}
[[ $publish_crate_requested == true || $publish_crate_requested == false ]] ||
  die "PUBLISH_CRATE must be true or false"
if [[ $phase == publish && $publish_crate_requested == true ]]; then
  : "${CARGO_REGISTRY_TOKEN:?Set the crates.io token}"
fi

stable_version='(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
sha256='^sha256:[0-9a-f]{64}$'
prerelease_suffix='-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*'
[[ $RELEASE_TAG =~ ^v${stable_version}(${prerelease_suffix})?$ ]] || die "Invalid release tag"
if [[ $phase == promote && $RELEASE_TAG == *-* ]]; then
  die "Only stable releases can promote latest"
fi
[[ $CANDIDATE_SHA =~ ^[0-9a-f]{40}$ ]] || die "Invalid candidate commit SHA"
[[ $IMAGE =~ ^ghcr\.io/[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$ ]] ||
  die "Expected IMAGE to be a lowercase GHCR repository without a tag"
[[ $DOCKERHUB_NAMESPACE =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "Invalid Docker Hub namespace"
[[ $AMD64_DIGEST =~ $sha256 && $ARM64_DIGEST =~ $sha256 && $AMD64_DIGEST != "$ARM64_DIGEST" ]] ||
  die "Expected distinct sha256 manifest digests for AMD64 and ARM64"

version=${RELEASE_TAG#v}
ghcr="docker://$IMAGE"
docker_hub="docker://docker.io/$DOCKERHUB_NAMESPACE/japka"
crate_api=https://crates.io/api/v1/crates
index_type=application/vnd.oci.image.index.v1+json
manifest_type=application/vnd.oci.image.manifest.v1+json

umask 077
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
authfile=$work/auth.json
printf '{"auths":{}}\n' > "$authfile"
layout=$work/layout
curl_options=(-q --silent --show-error --connect-timeout 10 --max-time 120
  --user-agent 'Japka release workflow (https://github.com/japka-org/japka)')

inspect() {
  skopeo inspect --authfile "$authfile" --retry-times 3 "$@"
}

copy() {
  skopeo copy --authfile "$authfile" --retry-times 3 --preserve-digests "$@"
}

verify_platform() {
  local source=$1 expected=$2 arch=$3 manifest=$4 actual
  inspect --raw "$source" > "$manifest" || die "Cannot read $source"
  actual=$(skopeo manifest-digest "$manifest") || die "Cannot hash $source"
  [[ $actual == "$expected" ]] || die "$source: expected $expected, got $actual"
  jq -e --arg media_type "$manifest_type" '
    .schemaVersion == 2 and .mediaType == $media_type and
    (.config.digest | type == "string") and (.layers | type == "array")
  ' "$manifest" > /dev/null || die "$source: expected one OCI image manifest"
  inspect --raw --config "$source" | jq -e --arg arch "$arch" --arg sha "$CANDIDATE_SHA" '
    .os == "linux" and .architecture == $arch and
    .config.Labels["org.opencontainers.image.revision"] == $sha
  ' > /dev/null || die "$source: platform or revision differs from the verified candidate"
}

prepare_platform() {
  local arch=$1 digest=$2 source
  source="oci-archive:$dist/linux-$arch.oci.tar"
  [[ -f $dist/linux-$arch.oci.tar ]] || die "Missing OCI archive for $arch"
  copy "$source" "oci:$layout:$arch"
  verify_platform "oci:$layout:$arch" "$digest" "$arch" "$work/$arch.json"
}

assemble_index() {
  local layout_index=$layout/index.json
  # OCI layout tags select a descriptor in index.json. Store the multiarch index
  # as its own content-addressed blob so skopeo can copy all of its instances.
  python3 - "$layout" "$index_type" "$manifest_type" "$version" "$CANDIDATE_SHA" \
    "$AMD64_DIGEST" "$ARM64_DIGEST" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

layout, index_type, manifest_type, version, revision, amd64, arm64 = sys.argv[1:]
layout = Path(layout)
blobs = layout / "blobs" / "sha256"
manifests = []
for architecture, digest in (("amd64", amd64), ("arm64", arm64)):
    manifests.append({
        "mediaType": manifest_type,
        "digest": digest,
        "size": (blobs / digest.removeprefix("sha256:")).stat().st_size,
        "platform": {"os": "linux", "architecture": architecture},
    })

index = {
    "schemaVersion": 2,
    "mediaType": index_type,
    "manifests": manifests,
    "annotations": {
        "org.opencontainers.image.version": version,
        "org.opencontainers.image.revision": revision,
    },
}
body = json.dumps(index, separators=(",", ":")).encode()
digest = hashlib.sha256(body).hexdigest()
(blobs / digest).write_bytes(body)
entrypoint = {
    "schemaVersion": 2,
    "manifests": [{
        "mediaType": index_type,
        "digest": f"sha256:{digest}",
        "size": len(body),
        "annotations": {"org.opencontainers.image.ref.name": "release"},
    }],
}
(layout / "index.json").write_text(json.dumps(entrypoint), encoding="utf-8")
PY
  index_digest=$(jq -er '.manifests[0].digest' "$layout_index")
}

# An empty result means the registry explicitly reported a missing manifest or
# repository. Auth, throttling, and transport failures must stop publication.
read_tag() {
  local ref=$1
  if inspect --raw "$ref" > "$work/tag.json" 2> "$work/inspect-error"; then
    skopeo manifest-digest "$work/tag.json"
  elif grep -Eiq 'manifest unknown|name unknown' "$work/inspect-error"; then
    return 0
  else
    cat "$work/inspect-error" >&2
    die "Could not resolve $ref"
  fi
}

verify_index() {
  local repo=$1 tag=$2 actual
  actual=$(read_tag "$repo:$tag") || exit 1
  [[ $actual == "$index_digest" ]] ||
    die "$repo:$tag: expected $index_digest, got ${actual:-missing}"
  verify_platform "$repo@$AMD64_DIGEST" "$AMD64_DIGEST" amd64 "$work/remote-amd64.json"
  verify_platform "$repo@$ARM64_DIGEST" "$ARM64_DIGEST" arm64 "$work/remote-arm64.json"
}

check_version_tag() {
  local repo=$1 existing
  existing=$(read_tag "$repo:$version") || exit 1
  [[ -z $existing || $existing == "$index_digest" ]] ||
    die "$repo:$version already points to $existing, expected $index_digest"
  printf '%s' "$existing"
}

# Frame the normalized manifest metadata and the original, byte-for-byte archive
# per Cargo's registry API. The crate is never extracted or repackaged.
prepare_crate() {
  local crate=$dist/japka-$version.crate
  [[ -f $crate ]] || die "Missing $crate"
  python3 - "$crate" "$version" "$work/crate-request" <<'PY'
import hashlib
import io
import json
import struct
import sys
import tarfile
import tomllib
from pathlib import Path

crate, version, request = sys.argv[1:]
archive = Path(crate).read_bytes()
root = f"japka-{version}"

with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
    def read_file(path):
        member = tar.getmember(f"{root}/{path}")
        if not member.isfile():
            raise SystemExit(f"Expected a regular file in crate: {path}")
        with tar.extractfile(member) as file:
            return file.read().decode("utf-8")

    manifest = tomllib.loads(read_file("Cargo.toml"))
    package = manifest["package"]
    if (package["name"], package["version"]) != ("japka", version):
        raise SystemExit("Crate name or version differs from the release")
    if package.get("publish") not in (None, True, ["crates-io"]):
        raise SystemExit("The package does not allow crates.io publication")
    readme_file = package.get("readme") or None
    readme = read_file(readme_file) if readme_file else None

dependencies = []
kinds = {"dependencies": "normal", "dev-dependencies": "dev", "build-dependencies": "build"}
for target, tables in [(None, manifest), *manifest.get("target", {}).items()]:
    for table, kind in kinds.items():
        for name, spec in tables.get(table, {}).items():
            if isinstance(spec, str):
                spec = {"version": spec}
            if spec.keys() & {"git", "path", "registry", "registry-index", "workspace"}:
                raise SystemExit(f"Unexpected non-registry dependency in packaged crate: {name}")
            original = spec.get("package")
            dependencies.append({
                "name": original or name,
                "version_req": spec["version"],
                "features": spec.get("features", []),
                "optional": spec.get("optional", False),
                "default_features": spec.get("default-features", True),
                "target": target,
                "kind": kind,
                "registry": None,
                "explicit_name_in_toml": name if original else None,
            })

metadata = {
    "name": "japka",
    "vers": version,
    "deps": dependencies,
    "features": manifest.get("features", {}),
    "authors": package.get("authors", []),
    "description": package.get("description"),
    "documentation": package.get("documentation"),
    "homepage": package.get("homepage"),
    "readme": readme,
    "readme_file": readme_file,
    "keywords": package.get("keywords", []),
    "categories": package.get("categories", []),
    "license": package.get("license"),
    "license_file": package.get("license-file"),
    "repository": package.get("repository"),
    "badges": manifest.get("badges", {}),
    "links": package.get("links"),
    "rust_version": package.get("rust-version"),
}
body = json.dumps(metadata, separators=(",", ":")).encode()
with Path(request).open("wb") as out:
    for data in (body, archive):
        out.write(struct.pack("<I", len(data)))
        out.write(data)
print(hashlib.sha256(archive).hexdigest())
PY
}

crate_status() {
  local status
  status=$(curl "${curl_options[@]}" -o "$work/crate-status" -w '%{http_code}' \
    "$crate_api/japka/$version") || die "Could not check crates.io for Japka $version"
  case $status in
    200)
      jq -e --arg version "$version" --arg checksum "$crate_checksum" '
        .version | .crate == "japka" and .num == $version and
        .checksum == $checksum and .yanked == false
      ' "$work/crate-status" > /dev/null ||
        die "crates.io already has Japka $version with different bytes or yanked status"
      printf '%s' present
      ;;
    404) printf '%s' missing ;;
    *) die "crates.io version lookup returned HTTP $status" ;;
  esac
}

publish_crate() {
  local upload_status status attempt
  status=$(crate_status)
  if [[ $status == present ]]; then
    printf 'crates.io already has the verified Japka %s\n' "$version"
    return
  fi

  printf 'Authorization: %s\n' "$CARGO_REGISTRY_TOKEN" > "$work/crate-auth"
  # A lost response or a duplicate response can mean the upload has already
  # succeeded. Check the published checksum before deciding whether to fail.
  upload_status=$(curl "${curl_options[@]}" -o "$work/crate-response" -w '%{http_code}' \
    -X PUT -H "@$work/crate-auth" -H 'Content-Type: application/octet-stream' \
    -H 'Accept: application/json' --data-binary "@$work/crate-request" "$crate_api/new") || upload_status=000
  for attempt in 1 2 3 4 5; do
    status=$(crate_status)
    if [[ $status == present ]]; then
      printf 'Verified the published Japka %s crate checksum\n' "$version"
      return
    fi
    if (( attempt < 5 )); then
      sleep 3
    fi
  done
  if [[ -s $work/crate-response ]]; then
    jq -r '.errors[]?.detail, .warnings.other[]?' "$work/crate-response" >&2 || true
  fi
  die "Could not verify crates.io publication of Japka $version (upload HTTP $upload_status)"
}

latest_action() {
  local repo=$1 current previous
  current=$(read_tag "$repo:latest") || exit 1
  if [[ -z $current ]]; then
    printf '%s' update
  elif [[ $current == "$index_digest" ]]; then
    printf '%s' unchanged
  else
    previous=$(jq -r '.annotations["org.opencontainers.image.version"] // empty' "$work/tag.json")
    if [[ -z $previous ]]; then
      # The legacy workflow set a version label on the image config only.
      previous=$(skopeo --override-os linux --override-arch amd64 inspect --authfile "$authfile" \
        --retry-times 3 --raw --config "$repo@$current" |
        jq -er '.config.Labels["org.opencontainers.image.version"]') ||
        die "Cannot determine the existing version of $repo:latest"
    fi
    [[ $previous =~ ^${stable_version}$ ]] || die "$repo:latest has invalid version $previous"
    [[ $previous != "$version" ]] ||
      die "$repo:latest already has version $version at $current, expected $index_digest"
    if ! python3 - "$previous" "$version" <<'PY'
import sys

previous, release = (tuple(map(int, version.split("."))) for version in sys.argv[1:])
sys.exit(previous > release)
PY
    then
      die "$repo:latest already points to the newer version $previous"
    fi
    printf '%s' update
  fi
}

update_docker_hub_metadata() {
  local api=https://hub.docker.com/v2 token repo
  repo="$api/repositories/$DOCKERHUB_NAMESPACE/japka"
  token=$(jq -nc --arg username "$DOCKERHUB_USERNAME" '{identifier:$username,secret:env.DOCKERHUB_TOKEN}' |
    curl "${curl_options[@]}" --fail --json @- "$api/auth/token" | jq -er .access_token)
  printf 'Authorization: Bearer %s\n' "$token" > "$work/hub-auth"
  cat > "$work/hub-overview" <<'MARKDOWN'
# Japka

Japka serves static files and routes HTTP requests to healthy application backends. The image includes a sample site and supports Linux on AMD64 and ARM64.

## Run the sample site

```sh
docker run --rm -p 127.0.0.1:8080:8080 japka/japka
```

Open <http://127.0.0.1:8080/>. To serve your own files, mount your site directory read-only at `/app/public`.

Use `latest` for the current release or pin a release by version. The latest image is also available from GHCR at `ghcr.io/japka-org/japka:latest`.

[Deployment guide](https://japka.org/docs/deployment/) | [Source and releases](https://github.com/japka-org/japka)
MARKDOWN
  jq -nc --rawfile overview "$work/hub-overview" \
    '{description:"Rust web server, reverse proxy, and load balancer.",full_description:$overview}' |
    curl "${curl_options[@]}" --fail-with-body -o /dev/null -X PATCH -H "@$work/hub-auth" \
      --json @- "$repo/"
  curl "${curl_options[@]}" --fail-with-body -o /dev/null -X PATCH -H "@$work/hub-auth" \
    --json '[{"slug":"web-servers","name":"Web servers"},{"slug":"networking","name":"Networking"}]' \
    "$repo/categories/"
}

prepare_platform amd64 "$AMD64_DIGEST"
prepare_platform arm64 "$ARM64_DIGEST"
assemble_index
inspect --raw "oci:$layout:release" > "$work/index.json"
[[ $(skopeo manifest-digest "$work/index.json") == "$index_digest" ]] ||
  die "The prepared multiarch index does not match $index_digest"

if [[ $phase == publish && $publish_crate_requested == true ]]; then
  crate_checksum=$(prepare_crate)
fi

printf '%s' "$github_token" | skopeo login --authfile "$authfile" --username "$GITHUB_ACTOR" --password-stdin ghcr.io
printf '%s' "$DOCKERHUB_TOKEN" | skopeo login --authfile "$authfile" --username "$DOCKERHUB_USERNAME" --password-stdin docker.io

if [[ $phase == publish ]]; then
  # Check all immutable coordinates before any upload. Recheck each image tag
  # immediately before its copy and verify it afterwards.
  for repo in "$ghcr" "$docker_hub"; do
    check_version_tag "$repo" > /dev/null
    if [[ $RELEASE_TAG != *-* ]]; then
      latest_action "$repo" > /dev/null
    fi
  done
  if [[ $publish_crate_requested == true ]]; then
    crate_status > /dev/null
  fi
  for repo in "$ghcr" "$docker_hub"; do
    existing=$(check_version_tag "$repo")
    if [[ -z $existing ]]; then
      copy --all "oci:$layout:release" "$repo:$version"
    fi
    verify_index "$repo" "$version"
  done
  if [[ $publish_crate_requested == true ]]; then
    publish_crate
  fi
else
  for repo in "$ghcr" "$docker_hub"; do
    verify_index "$repo" "$version"
    latest_action "$repo" > /dev/null
  done
  update_docker_hub_metadata
  for repo in "$ghcr" "$docker_hub"; do
    action=$(latest_action "$repo")
    case $action in
      update)
        copy --all "$repo@$index_digest" "$repo:latest"
        verify_index "$repo" latest
        ;;
      unchanged) verify_index "$repo" latest ;;
    esac
  done
fi
printf 'Verified index for Japka %s: %s\n' "$version" "$index_digest"
