# Release Japka

The **Japka release candidate** workflow tests the commit selected on `main` and publishes the exact artifacts that passed. All required jobs use GitHub-hosted runners. [Release workflow](../.github/workflows/release-candidate.yml)

| Release mode | GitHub Releases | GHCR and Docker Hub | crates.io |
| --- | --- | --- | --- |
| Stable | Native archives, packaged crate, Kubernetes manifest, checksums and evidence | Linux AMD64 and ARM64 images tagged with the version and `latest` | Verified `japka` crate |
| Prerelease, such as `X.Y.Z-rc.1` | GitHub prerelease with the same asset types | Both architectures tagged with the prerelease version only | Verified `japka` prerelease crate |
| Dry run | Verified bundle retained in GitHub Actions only | Skipped | Skipped |

## Prepare the version

Update the package version in `Cargo.toml`, refresh the `japka` entry in `Cargo.lock`, and update the version in `docs/README.md`. For a stable release, choose a version newer than the latest stable GitHub release. Commit the changes and push them to `main`. The workflow creates the `vX.Y.Z` tag at the verified commit.

Image publication uses the GitHub Actions token for GHCR and the repository variable `DOCKERHUB_USERNAME` and secret `DOCKERHUB_TOKEN` for Docker Hub. The optional `DOCKERHUB_NAMESPACE` variable defaults to `japka`. To publish to crates.io, configure the repository secret `CARGO_REGISTRY_TOKEN` with permission to publish `japka`.

## Write security release notes

Coordinate disclosure privately while preparing the fix. When the fixed packages are available, publish a short security note with the release. Name the affected feature or configuration, explain the impact in operator terms, and give the fixed version and any rollout action, such as a restart. Include an affected version range only after verifying it. Link the public advisory or CVE when available.

Keep implementation details in the relevant operator guide and omit payloads and reproduction steps from the release notes. The [0.4.6 release notes](https://github.com/japka-org/japka/releases/tag/v0.4.6) show how to describe two fixes and a restart condition in one paragraph.

## Start the workflow

To publish a stable release or prerelease to GitHub Releases, GHCR, Docker Hub and crates.io, run this from the checkout.

```sh
gh workflow run release-candidate.yml --ref main -f mode=release
```

For a release that explicitly skips crates.io, append `-f publish_crate=false`. The versioned images still go to both registries.

To rehearse all checks and save a verified bundle, use `mode=verify`. For package checks alone, use `mode=package-only`. Both are dry runs. A release runs its own checks, so a rehearsal is optional.

```sh
gh workflow run release-candidate.yml --ref main -f mode=verify
```

To pin the request to a reviewed commit, append `-f candidate_sha="$(git rev-parse HEAD)"` from that checkout. Preflight stops if `main` has moved. Open the run URL printed by GitHub CLI or follow its numeric ID with `gh run watch RUN_ID --exit-status`.

## What CI checks

- **Native archives.** Hosted Linux AMD64, Windows AMD64 and macOS ARM64 runners extract and start their packaged binary. They check the bundled homepage, mounted content, the path and query forwarded to a backend, and what happens after the backend stops. Japka must return HTTP 502 for the proxied request and keep serving the static site. The Unix jobs also exercise file transfers, reload and HTTP/3. Windows exercises TransmitFile and HTTP/3.
- **Container images.** Linux AMD64 and ARM64 runners pull each candidate by digest through a temporary Docker registry and exercise the same HTTP behavior.
- **Load sanity.** The Linux and Windows native archives and both Docker images each receive 64 static and 64 proxy requests from four clients. Every response must return HTTP 200 with the expected bytes. Timeouts and mismatches fail the check. Throughput and p95 latency are recorded for review. A longer Apple Silicon benchmark is available separately. [Benchmark guide](performance.md)
- **Full verification.** The `verify` and `release` modes also run the Rust and live feature suites. The verification job binds the HTTP reports, native archive checksums and image digests to the selected commit in `release-evidence.json`.

To exercise the packaged HTTP harness locally, use a native archive for your host or an image in your Docker runtime.

```sh
python3 checks/release_candidate.py --archive /path/to/japka-VERSION-linux-amd64.tar.gz --version VERSION
python3 checks/release_candidate.py --image LOCAL_IMAGE --version VERSION --runtime docker
```

## Confirm publication or retry

Find `rc-RUN_ID-verified` under the run’s **Artifacts**. Inside, `release-evidence.json` records the candidate SHA and each target’s HTTP checks, including `checks.load_smoke` on the four load-tested targets.

Wait for **publish** to succeed. It stages GitHub assets, publishes and verifies both versioned images and the selected crate, then publishes the GitHub release. Only stable releases promote the image registries’ `latest` tags. The default image repositories are `ghcr.io/japka-org/japka` and `docker.io/japka/japka`.

If a build, test or evidence job fails, inspect the first failing step. For a transient failure, choose **Re-run all jobs** to produce a complete set of artifacts in one attempt. For a code fix, push the fix and dispatch a new run at that commit.

If **publish** fails after verification, choose **Re-run failed jobs** on the original release run. It reuses the verified bundle and checks assets and tags already written. Investigate a conflicting checksum or version tag before retrying.
