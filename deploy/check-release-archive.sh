#!/usr/bin/env bash
set -euo pipefail

platform=$1
version=$2
dist="$PWD/release-dist"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir "$dist"
rustup update stable --no-self-update
rustup default stable
case "$platform" in
  macos-arm64)
    [[ $(uname -m) == arm64 ]]
    rustup target add aarch64-apple-darwin
    RELEASE_TAG="v$version" bash deploy/package-macos.sh arm64 "$dist"
    rm "$dist/"*.sha256
    archive="$dist/japka-$version-$platform.tar.gz"
    ;;
  linux-amd64 | windows-amd64)
    [[ ${RUNNER_ARCH:-X64} == X64 ]]
    cargo build --locked --release
    mkdir "$stage/japka"
    cp -R public notices README.md LICENSE "$stage/japka/"
    if [[ $platform == windows-amd64 ]]; then
      cp target/release/japka.exe "$stage/japka/"
      archive="$dist/japka-$version-$platform.zip"
      (cd "$stage" && python -m zipfile -c "$archive" japka)
    else
      cp target/release/japka "$stage/japka/"
      archive="$dist/japka-$version-$platform.tar.gz"
      tar -C "$stage" -czf "$archive" japka
      cargo package --locked
      cp "target/package/japka-$version.crate" deploy/kubernetes.yaml "$dist/"
    fi
    ;;
  *) exit 2 ;;
esac

python -m pip install 'aioquic==1.9.2' 'h2==4.3.0'
python checks/release_candidate.py --archive "$archive" --version "$version" \
  --extract-to "$stage/extracted" | tee "$dist/http.json"

# Use a Windows absolute path when a Windows Python launches the packaged .exe.
JAPKA=$(python -c 'import os, pathlib, sys; sys.stdout.write(str(pathlib.Path(sys.argv[1]).resolve() / "japka" / ("japka.exe" if os.name == "nt" else "japka")))' "$stage/extracted")
export JAPKA
python -c 'from pathlib import Path; from hashlib import file_digest; import os; print(file_digest(Path(os.environ["JAPKA"]).open("rb"), "sha256").hexdigest())' \
  > "$dist/binary.sha256"
(
  case "$platform" in
    windows-amd64)
      python checks/windows_transmitfile.py
      python checks/edge_routing.py --http3-smoke
      ;;
    *)
      python checks/sendfile.py
      python checks/reload.py --http3
      python checks/edge_routing.py --http3
      if [[ $platform == linux-amd64 ]]; then python checks/asset_cache.py; fi
      ;;
  esac
) 2>&1 | tee "$dist/platform.log"
