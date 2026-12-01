#!/usr/bin/env bash
set -euo pipefail

work=$1
[[ $(uname -m) == arm64 && $(uname -s) == Darwin ]]
container system status
mkdir -p "$work/reports" "$work/baseline" "$work/candidate"
reports="$work/reports"
baseline_archive="japka-${PREVIOUS_TAG#v}-macos-arm64.tar.gz"
candidate_archive="$work/native/japka-$VERSION-macos-arm64.tar.gz"
sha_sidecar="$work/baseline/$baseline_archive.sha256"
gh release download "$PREVIOUS_TAG" --repo "$GITHUB_REPOSITORY" --dir "$work/baseline" \
  --pattern "$baseline_archive" --pattern "$baseline_archive.sha256"
# Verify the expected file only. Do not interpret paths from a remote checksum file.
baseline_sha=$(awk 'NR == 1 {print $1}' "$sha_sidecar")
[[ "sha256:$baseline_sha" == "$PREVIOUS_ARCHIVE" ]]
[[ "$(shasum -a 256 "$work/baseline/$baseline_archive" | cut -d' ' -f1)" == "$baseline_sha" ]]
python3 -m tarfile --filter data -e "$work/baseline/$baseline_archive" "$work/baseline/extracted"
# Python's command-line extractor applies the data filter and preserves executable mode.
python3 -m tarfile --filter data -e "$candidate_archive" "$work/candidate"

image="$work/image/linux-arm64.oci.tar"
candidate_ref="docker.io/library/japka:$RC_PREFIX"
# Import under an isolated local name without changing the tested manifest or layers.
python3 deploy/release-evidence.py apple-copy "$image" "$work/apple.oci.tar" "$candidate_ref"
cleanup() {
  container image delete "$candidate_ref" >/dev/null 2>&1 || true
  rm -rf "$work/apple.oci.tar" "$work/baseline" "$work/candidate" "$work/native" "$work/image"
}
trap cleanup EXIT
container image load --input "$work/apple.oci.tar"
container image pull --platform linux/arm64 "$PREVIOUS_IMAGE"
candidate_digest=$(python3 deploy/release-evidence.py image "$image" arm64 "$VERSION" | python3 -c 'import json,sys; print(json.load(sys.stdin)["manifest_digest"])')
container image inspect "$candidate_ref" | python3 -c '
import json, sys
image, = json.load(sys.stdin)
matches = [v["digest"] for v in image["variants"]
           if v["platform"]["os"] == "linux" and v["platform"]["architecture"] == "arm64"]
if matches != [sys.argv[1]]:
    sys.exit(f"Unexpected imported ARM64 digest: {matches}")
' "$candidate_digest"
python3 checks/release_candidate.py --image "$candidate_ref" --version "$VERSION" --runtime apple | tee "$reports/apple-http.json"

cargo +stable build --manifest-path perf/Cargo.toml --release --locked
python3 perf/release_candidate.py \
  --candidate-binary "$work/candidate/japka/japka" \
  --baseline-binary "$work/baseline/extracted/japka/japka" \
  --candidate-image "$candidate_ref" --candidate-image-digest "$candidate_digest" \
  --baseline-image "$PREVIOUS_IMAGE" --baseline-image-digest "$PREVIOUS_ARM64" \
  --candidate-sha "$CANDIDATE_SHA" --prior-tag "$PREVIOUS_TAG" --output "$reports/benchmark"
printf '%s\n' "$baseline_sha" > "$reports/baseline-archive.sha256"
