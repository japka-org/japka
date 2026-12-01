# Deploy Japka

Install the CLI with Cargo to serve files from your machine, run the published container for a bundled sample site, or deploy the release manifest to Kubernetes. Each example ends with an HTTP request so you can verify what a client receives.

## Let your AI help you set up Japka

[Copy the setup prompt from the documentation home](README.md#get-running).

## Install with Cargo

Cargo compiles Japka and its native HTTP/3 dependencies. Install the [source build prerequisites](#source-build-prerequisites) before running:

```sh
cargo install --locked japka
japka --version
```

Prebuilt archives are available for Linux x86-64, Apple Silicon macOS, and Windows x86-64. [Release assets](https://github.com/japka-org/japka/releases/latest)

To serve an existing site, open a terminal in the directory containing your **public website files**. Check that Japka can read the site, then start the server.

```sh
DOCUMENT_ROOT=. japka config test && DOCUMENT_ROOT=. japka
```

If you don’t have a site yet, create a temporary directory with a single page and serve it.

```sh
export DOCUMENT_ROOT="$(mktemp -d)"
printf '%s\n' 'Hello from Japka' > "$DOCUMENT_ROOT/index.html"
japka config test && japka
```

With the server running, use a second terminal to fetch the page. The sample returns `Hello from Japka`. Press Ctrl-C in the server terminal to stop it.

```sh
curl --fail http://127.0.0.1:8080/
```

Japka serves `./public` by default. Set `DOCUMENT_ROOT` to change the site directory and `LISTEN` to change the bind address. To send requests under `/api/` to an application on the same machine, start Japka with `UPSTREAMS=127.0.0.1:9001` and your usual document root. [Routing and load balancing](routing.md)

## Docker

The published image includes a sample site and supports Linux AMD64 and ARM64. The command below pulls from [Docker Hub](https://hub.docker.com/r/japka/japka) and serves the site on port 8080. To pull from GitHub Container Registry (GHCR), use `ghcr.io/japka-org/japka:latest` as the image name.

```sh
docker run --rm --name japka -p 127.0.0.1:8080:8080 japka/japka
```

In a second terminal, run `curl --fail http://127.0.0.1:8080/`. Look for **Japka is running** in the response. Run `docker stop japka` before starting another example on the same port.

### Serve your own site

From the directory containing your public website files, mount that directory read-only over the image’s document root. The image runs as UID/GID `10001:10001` and needs permission to read files and traverse directories.

```sh
docker run --rm -p 127.0.0.1:8080:8080 \
  --mount "type=bind,src=$PWD,dst=/app/public,readonly" \
  ghcr.io/japka-org/japka:latest
```

For a reverse proxy, attach Japka to the backend’s Docker network. For example, add `--network app-net -e UPSTREAMS=api:9001` before the image name if the backend is reachable as `api` on that network.

### Use a configuration file

If your routes are in `config/japka.json`, mount the directory and validate the file inside the image. Include any site or certificate mounts the server will use.

```sh
docker run --rm --mount "type=bind,src=$PWD/config,dst=/etc/japka,readonly" \
  -e JAPKA_CONFIG=/etc/japka/japka.json ghcr.io/japka-org/japka:latest config test
```

To start the server, keep the mounts and environment, add `-p 127.0.0.1:8080:8080` before the image name, and omit the trailing `config test`.

## Kubernetes

The [Kubernetes manifest](../deploy/kubernetes.yaml) runs two replicas of the published Japka image and exposes a ClusterIP Service on TCP port 8080. You need `kubectl` and a cluster whose nodes can pull the GHCR image specified in the manifest. To use Docker Hub, set the Japka container’s `image` to `japka/japka` in your copy of the manifest. Download the manifest to your deployment directory and check which cluster you are targeting.

```sh
curl -fL -o kubernetes.yaml https://raw.githubusercontent.com/japka-org/japka/main/deploy/kubernetes.yaml
kubectl config current-context
```

Review the manifest and choose an existing namespace. The example uses `default`. For a reproducible production rollout, replace the image’s `:latest` tag in the manifest with the release image digest before applying it.

```sh
namespace=default
kubectl -n "$namespace" apply -f kubernetes.yaml
kubectl -n "$namespace" rollout status deployment/japka
kubectl -n "$namespace" get deployment japka
kubectl -n "$namespace" port-forward service/japka 8080:8080
```

Check that the Deployment reports **2/2** ready. Leave the port-forward running and use `curl --fail http://127.0.0.1:8080/` in another terminal to verify the bundled page. The Service is reachable inside the cluster as `japka:8080` from the same namespace.

To serve your own site, mount a read-only volume at `/app/public` or supply an image containing your files. To proxy to a Service named `api` in the same namespace, add `UPSTREAMS` with value `api:9001` to the Japka container’s `env` in the manifest. Apply the edited file and check an application URL under `/api/`.

## Review configuration changes

Run `japka config test` with the same working directory, environment, and files that the service will use. To review a proposed JSON file, run `japka config plan active.json candidate.json --json` and inspect its `review` entries. Unix processes can reload supported file settings with SIGHUP. Changes to startup environment variables require a new process. [Configuration review walkthrough](config-review.md) · [Reload procedure](reload.md)

### Verify the deployment

- [ ] Both replicas report ready.
- [ ] A request through the forwarded Service returns HTTP 200.
- [ ] The response contains the bundled page or the content you deployed.

## Other deployment options

- **Prebuilt binaries.** The release archives include the executable and sample site. Extract the archive and start Japka from the directory containing `public/`. [Release downloads](https://github.com/japka-org/japka/releases/latest)
- **TLS and additional ports.** HTTPS uses TCP. For HTTP/3 with a single default certificate, also expose UDP on the TLS port. For TCP or UDP forwarding, expose each listener’s port and protocol on the Service. [HTTPS and HTTP/3 on Kubernetes](edge.md#kubernetes-tls-and-http3) · [TCP and UDP forwarding](streams.md#kubernetes)

### Build from source

Install the [source build prerequisites](#source-build-prerequisites), then run `cargo build --release --locked` from the repository root. To build an image with the native tools installed in the build stage, run `docker build -f deploy/Dockerfile -t japka .`.

#### Source build prerequisites

Both a Cargo install and a repository build need a stable Rust toolchain (HTTP Kit requires Rust 1.95 or newer), CMake 3.22 or newer, and native tools for quiche and BoringSSL.

- On Debian or Ubuntu, install `build-essential cmake clang libclang-dev`.
- On macOS, install the Xcode Command Line Tools and CMake.
- On Windows x86-64, install the Visual Studio C++ Build Tools, CMake, LLVM, and NASM. If bindgen cannot find LLVM, set `LIBCLANG_PATH` to the LLVM `bin` directory.

### Apple containers

On Apple silicon, Apple’s `container` can run the same GHCR image. Start the runtime with `container system start`, then use `container run --rm -p 127.0.0.1:8080:8080 ghcr.io/japka-org/japka:latest`.

### Native Windows

Install the [Windows build prerequisites](#source-build-prerequisites) and run `cargo install --locked japka`, or download the prebuilt Windows archive. In PowerShell, open the public site directory, validate the configuration, and start the server.

```powershell
$env:DOCUMENT_ROOT = (Get-Location).Path
japka config test
if ($LASTEXITCODE -eq 0) { japka }
```

Verify the page with `curl.exe --fail http://127.0.0.1:8080/` from another terminal. Restart the process after changing its configuration.

## Verify a release candidate

Run **Japka release candidate** from the repository’s default branch. Pass the full SHA of the selected branch revision as `candidate_sha`. The workflow requires it to match the dispatch commit, so a branch update between selecting the SHA and dispatching the run causes preflight to fail. Both dry-run modes accept SemVer prerelease versions such as `X.Y.Z-rc.1`.

| Mode | Result |
| --- | --- |
| `package-only` | Hosted dry run. Builds and tests all three native archives and both Linux images. Saves the checksummed payloads and evidence. Requires only GitHub-hosted runners. |
| `verify` | Full dry run. Adds the existing feature workflow, the Apple container HTTP check, and the timed Mac comparison. Saves the full evidence and performance reports. |
| `release` | Explicit publication request. Runs the full gate on this dispatch, then publishes a stable release or GitHub prerelease according to the Cargo version. |

For a hosted dry run from a checkout of the current default branch:

```sh
candidate=$(git rev-parse HEAD)
gh workflow run release-candidate.yml --ref main \
  -f candidate_sha="$candidate" -f mode=package-only
```

The full gate requires a dedicated Apple Silicon GitHub Actions runner with the `japka-release-performance` label, Apple `container` running under the runner account, and stable Rust, Python 3.13+, GitHub CLI, and the native build prerequisites on its PATH. Make the runner available through a runner group that only allows trusted workflows, including this workflow on the default branch. Reserve the Mac for the run so that both releases use the same host and load client under comparable conditions. Until a runner is available, `verify` and `release` will wait for one. The hosted dry run remains available without a Mac runner or registry credentials, including while a full run is waiting for the Mac.

Full verification calls the existing feature workflow on the candidate SHA, including its Rust and live feature checks. The gate tests the archives after extraction and the exported OCI images by digest through a temporary Docker registry on each Linux runner. Each run checks the bundled homepage, a configured site, the path and query received by the backend, and the HTTP 502 and surviving static site after the backend stops. Packaged macOS and Linux binaries also exercise native file transfer, reload and HTTP/3. The Windows archive exercises TransmitFile and HTTP/3. The Mac compares the candidate with the previous published GitHub archive and the corresponding Docker Hub image. It runs three alternating pairs per environment using the existing load suite. HTTP or benchmark failures block release. The reports include throughput and tail-latency changes for review, with numerical limits left unset.

Find `rc-RUN_ID-verified` under the run’s **Artifacts**. Its `release-evidence.json` records the commit, payload checksums, tested image digests, and acceptance results. Full runs also include the raw Mac reports and their summary. The attempt-specific build artifacts are available for troubleshooting. To run the same HTTP checks with local artifacts:

```sh
python3 checks/release_candidate.py --archive /path/to/japka-VERSION-macos-arm64.tar.gz --version VERSION
python3 checks/release_candidate.py --image LOCAL_IMAGE --version VERSION --runtime apple
```

Set the version in Cargo and update the lockfile before dispatching `release`. The workflow creates the corresponding `v` tag at the checked commit if it is absent and rejects a tag at a different commit.

- **Prerelease.** A Cargo version such as `X.Y.Z-rc.1` publishes a public GitHub prerelease with the tested archives, checksums, and reports. The workflow stages the assets on a draft before publishing it. The GitHub, GHCR, and Docker Hub `latest` aliases keep pointing to the stable release. The verified OCI archives stay in the workflow artifact. Use the default `publish_crate=false`. This path needs only the GitHub Actions token for publication.
- **Stable release.** Use `X.Y.Z` newer than the latest stable release. The job stages the GitHub assets, publishes the version pins to GHCR and Docker Hub, publishes the GitHub release, and then promotes both registry `latest` tags. Docker Hub publication needs the configured credentials. The previous image and publication target use the configured Docker Hub namespace, which defaults to `japka`. Set `publish_crate=true` and configure the crates.io token to also publish the verified crate.

If a build, test, or evidence job fails before the bundle is sealed, use **Re-run all jobs** after resolving any transient failure. This produces all intermediate artifacts in one attempt. If **publish** fails, use **Re-run failed jobs** on the original release request while its verified artifact remains available. The publish job reuses that bundle, checks any existing assets and registry version pins, and continues from the completed writes. A conflict in an existing version or asset requires investigation before retrying. Keep the verified bundle until publication has completed.
