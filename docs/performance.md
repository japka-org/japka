# Japka performance

Measure static file delivery and reverse-proxy throughput against a native binary or Apple container. The suite checks the status and bytes of every measured response. [Run the end-to-end suite](#run-the-end-to-end-suite)

## Native macOS and Apple containers

The published Japka 0.3.0 macOS ARM64 binary and Linux ARM64 image ran on an M4 Mac mini with 16 GiB RAM, macOS 27.2.1, and Apple `container` 1.2.0. The container had two vCPUs and 1 GiB RAM. Each Japka process used one network worker and one blocking worker. Both environments used the default upstream client.

The table shows medians from three Goose runs per environment with 64 concurrent users, two seconds of warm-up, and five measured seconds per workload. The client ran on the Mac and measured complete HTTP/1.1 responses over loopback or the guest’s forwarded port. All 6,089,368 measured responses returned HTTP 200 and matched the expected bytes. [Per-run measurements](performance-v0.3.0.csv) · [Release artifacts](https://github.com/japka-org/japka/releases/tag/v0.3.0)

| HTTP/1.1 GET | Native req/s | Native p95 (ms) | Container req/s | Container p95 (ms) |
| --- | ---: | ---: | ---: | ---: |
| Static 4 KiB | 139,020 | 0.564 | 62,677 | 1.352 |
| Proxy 4 KiB | 76,033 | 0.988 | 44,954 | 1.704 |
| Static 256 KiB | 22,115 | 3.472 | 13,974 | 5.536 |
| Proxy 256 KiB | 14,430 | 5.792 | 10,912 | 7.136 |

## Run the end-to-end suite

The standalone Goose client in `perf/` runs each of the four workloads separately. It uses HTTP/1.1 keep-alive, reads every body, and verifies HTTP 200 and every fixture byte. Each transaction covers one complete response, including validation. A bad status, wrong protocol, truncated transfer, or changed byte fails the run. Japka’s published Cargo package has no load-test dependencies. [Goose client](../perf/src/main.rs) · [Suite launcher](../perf/run.py)

From the repository root, build the server and client once. Install the [native build tools](deployment.md#build-from-source) before building the server. The smoke check starts a temporary frontend and origin and sends ten requests per workload. Linux CI runs this correctness check on pushes and pull requests.

```sh
cargo build --release --locked
cargo build --manifest-path perf/Cargo.toml --release --locked
python3 perf/run.py --japka target/release/japka --smoke
```

For a timed run, select the native binary or an Apple container image. The Mac runs the same load client in both cases. The container launcher puts the origin inside the frontend's guest and publishes the frontend on loopback. The following commands use 64 concurrent users, two seconds of warm-up, and ten measured seconds per workload. They create a new directory for each run.

```sh
runs=$(mktemp -d)
python3 perf/run.py --japka target/release/japka --users 64 --warmup 2 --seconds 10 --output "$runs/native"

# With Apple's container service running on an ARM64 Mac
container build --platform linux/arm64 -t japka:perf -f deploy/Dockerfile .
python3 perf/run.py --image japka:perf --users 64 --warmup 2 --seconds 10 --output "$runs/guest"
```

Each case produces a Goose JSON report and a compact summary with the validated response count, requests/s and **full-transaction p95 in microseconds**. The suite computes timed throughput over the measured hold and the completion of in-flight requests, using microsecond phase timestamps. Goose's built-in HTTP request percentiles measure time to response headers. Use the transaction p95 when comparing complete transfers. `run.json` records the conditions of a successful suite. Use `--case proxy-4k` to time one workload and `--output` to choose an unused directory. [Goose response timing](https://docs.rs/goose/0.19.2/goose/goose/struct.GooseResponse.html#method.discard_body)

### Compare revisions

Run the same client against the baseline and candidate binaries or images on the same host. Alternate their order and keep the native and container comparisons separate. The command below compares the per-case medians of three timed runs per build. With the optional 5% tolerance it exits with status 1 if throughput falls or p95 rises by more than 5% for any case. Without a tolerance it prints the changes. Shared CI runners use the smoke check because their timing varies. [Comparison tool](../perf/compare.py)

```sh
python3 perf/compare.py \
  --baseline "$runs/baseline-1" "$runs/baseline-2" "$runs/baseline-3" \
  --candidate "$runs/candidate-1" "$runs/candidate-2" "$runs/candidate-3" \
  --max-regression 5
```

For Apple container comparisons, keep the guest CPU and memory limits and the host network path consistent across runs.

### Memory used by pending cache misses

On an M4 Mac running macOS 27.2.1, 64 clients requested distinct URLs through the release build at `ab4a890`. Each run validated 16,384 complete 4 KiB responses from a loopback origin with a 5 ms delay. The origin held the first 64 requests until all arrived so the client could sample Japka's resident memory (RSS) before any response body entered the cache. A separate burst then fetched 64 new URLs twice and counted cache hits on the second pass.

| Cache mode | RSS with 64 pending (MiB) | Sampled peak RSS (MiB) | Requests/s | Full-response p95 (ms) | Revisit hits |
| --- | ---: | ---: | ---: | ---: | ---: |
| Disabled | 13.00 | 14.60 | 6,897 | 10.65 | 0/64 |
| Enabled, independent misses | 14.09 | 17.76 | 10,512 | 8.25 | 64/64 |
| Enabled, coalesced misses | 14.05 | 17.55 | 7,643 | 10.64 | 16/64 |
| Trial cap of 16 distinct keys, independent misses | 14.06 | 17.99 | 6,765 | 10.69 | 16/64 |

Values are medians of six runs per binary and mode, with the run order rotated. Even the two cache-disabled controls ranged from 6,111 to 10,744 requests/s across runs. The timings do not establish a throughput improvement. The revisit counts were identical across repeats. [All 36 runs](cache-miss-replay-m4.csv)

An isolated allocator probe counted 63,476 bytes retained by 64 independent lookups with short paths and four ordinary headers. Applying the existing 16-key coalescing limit to independent lookups reduced that to 15,908 bytes. Saving 46.5 KiB cost 48 additional origin requests on the immediate reread, so Japka keeps independent fills eligible. Key sizes and the number of simultaneous misses determine the cost on other workloads. [Allocator probe](../perf/cache-miss-trial/heap.rs) · [Trial patch](../perf/cache-miss-trial/cap.patch)

To repeat the replay, install uv and run the commands below. Pass a second release binary to compare revisions. The runner uses one Japka network worker and emits a JSON line per run. [Replay script](../perf/cache_misses.py)

```sh
cargo build --release --locked
uv run --script perf/cache_misses.py target/release/japka > target/cache-misses.jsonl
```

To reproduce the published comparison on macOS or Linux, use a checkout with the history for `ab4a890` (server) and `1ac8bcb` (replay). With uv and the [native build dependencies](deployment.md#build-from-source) available, run `sh perf/cache-miss-trial/run.sh`. It builds both release binaries in a temporary directory, prints the retained bytes and tracked keys for each to stderr, and writes the 36 replay measurements to stdout. [Comparison runner](../perf/cache-miss-trial/run.sh)

### Single-URL measurements

**oha 1.17.0** measures one URL and reports throughput, full-response p95 and p99, HTTP status counts, and transport errors in JSON. Set `url` to the fixture URL and `fixture` to its local file. The command checks the fixture bytes once before the run and verifies the status and error counts afterward. [oha usage](https://github.com/hatoo/oha/tree/v1.17.0#usage) · [JSON fields and units](https://github.com/hatoo/oha/blob/v1.17.0/schema.json) · [Full-body timing](https://github.com/hatoo/oha/blob/v1.17.0/src/client.rs#L711-L749)

```sh
set -eu
cargo install --locked oha --version 1.17.0
curl -fsS "$url" | cmp "$fixture" -
oha --http-version 1.1 --disable-compression --no-tui --output-format json \
  -c 64 -z 5s -w -t 2s "$url" > oha.json
jq -e 'select((.statusCodeDistribution | keys) == ["200"] and
              .errorDistribution == {} and .metrics.requests_per_sec > 0) |
       {responses: .statusCodeDistribution["200"], requests_per_sec: .metrics.requests_per_sec,
        p95_ms: .metrics.latency_ms.p95, p99_ms: .metrics.latency_ms.p99}' oha.json
```
