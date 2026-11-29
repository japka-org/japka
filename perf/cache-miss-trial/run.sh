#!/bin/sh
# Rebuild the two variants measured in docs/performance.md in an isolated directory.
set -eu
root=$(git rev-parse --show-toplevel)
trial=$(mktemp -d)
trap 'rm -rf "$trial"' EXIT
git -C "$root" archive -o "$trial/source.tar" ab4a890ee7dca64ebf5c61b2314f5ae179c87ebb
cd "$trial"
tar -xf source.tar
export CARGO_TARGET_DIR="$PWD/target"
unset RATE_LIMIT COMPRESS ALLOW_IPS DENY_IPS
git -C "$root" show 1ac8bcb4127edc87bfc7852389e1b8e7dd0dab54:perf/cache_misses.py > perf/cache_misses.py

cat "$root/perf/cache-miss-trial/heap.rs" >> src/policy.rs
for variant in baseline capped; do
    if [ "$variant" = capped ]; then
        git apply "$root/perf/cache-miss-trial/cap.patch"
    fi
    cargo build --release --locked
    cp "$CARGO_TARGET_DIR/release/japka" "$variant"
    echo "$variant independent misses" >&2
    CACHE_TTL=30 CACHE_COALESCE=0 cargo test --release --locked \
        policy::retained_key_probe::pending_heap -- --exact --test-threads=1 --nocapture >&2
done
uv run --script perf/cache_misses.py "$PWD/baseline" "$PWD/capped"
