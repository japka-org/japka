# [![Japka](https://japka.org/generated/wordmark.webp)](https://japka.org/)

Japka is a web server, reverse proxy, and load balancer written in Rust. It can serve your website from disk and forward requests under `/api/` to your application. When the application runs on several backends, Japka distributes requests across them.

> [!WARNING]
> Japka is in early development and may contain bugs or security vulnerabilities. Test your configuration in a staging environment before routing production traffic through it.

[Project website](https://japka.org/) · [Operator guides](https://japka.org/docs/)

- **Routing and protocols.** Route by hostname and path, serve HTTPS over HTTP/1.1 and HTTP/2 with optional HTTP/3, and proxy WebSocket connections.
- **Health checks and reloads.** Send traffic to healthy backends and update routes and certificates on Unix while existing requests finish.
- **AI-assisted configuration.** Open the **AI agent** tab in the quickstart to copy a setup prompt. It asks your agent to validate the proposed setup and wait for approval before deployment. [Open the quickstart](https://japka.org/#quickstart)

## What's new in 0.5.0

- HTTP Kit serves HTTP/1.1 and uses quiche for HTTP/3 with a single default certificate on Linux, macOS and Windows. HTTPS with named or managed certificates uses HTTP/2 and HTTP/1.1. [HTTPS guide](docs/edge.md)
- The pooled HTTP(S) client handles all HTTP upstreams. [Upgrading from 0.4.x](docs/migration.md#upgrading-from-japka-04x)

### Changes introduced in 0.4.1

Japka uses buffered HTTPS file delivery on Linux when it cannot identify an accelerated kernel AES-GCM driver. HTTP/1.1 watches for disconnects on proxy requests, including on plaintext listeners with direct file delivery. [Static file delivery](docs/static-io.md) · [Connection handling](docs/routing.md#http11-client-disconnects)

### Changes introduced in 0.4.0

- Eligible large HTTPS HTTP/1.1 downloads use native sendfile on Linux 6.13 or newer with eligible kernel TLS and compression disabled. [Static file delivery](docs/static-io.md)
- Proxy managers can reload per-host HTTPS redirects, HSTS, and response actions alongside routes and certificates. Route hosts now accept leading wildcards. [Per-host settings](docs/edge.md#per-host-settings-for-proxy-managers) · [Virtual hosts](docs/routing.md)

## Install with Cargo

Install the [native build prerequisites](docs/deployment.md#source-build-prerequisites) first.

```sh
cargo install --locked japka
```

From the directory containing your **public website files**, start Japka and open <http://127.0.0.1:8080/>.

```sh
DOCUMENT_ROOT=. japka config test && DOCUMENT_ROOT=. japka
```

Try the [sample site](https://japka.org/docs/deployment/#install-with-cargo) or download a prebuilt binary for Linux x86-64, Apple Silicon macOS, or Windows x86-64. [Release downloads](https://github.com/japka-org/japka/releases/latest) · [Japka on crates.io](https://crates.io/crates/japka)

## Run with Docker

```sh
docker run --rm -p 127.0.0.1:8080:8080 ghcr.io/japka-org/japka:latest
```

Open <http://127.0.0.1:8080/> for the bundled site. [Mount your own site](https://japka.org/docs/deployment/#serve-your-own-site) · [Deploy to Kubernetes](https://japka.org/docs/deployment/#kubernetes)

## Use Japka with a coding agent

Start with the [operator instructions](https://japka.org/AGENTS.md). Agents can use the [documentation index](https://japka.org/llms.txt) to find individual Markdown guides or fetch the [complete guide bundle](https://japka.org/llms-full.txt) in one request. Each published guide also has **Copy as Markdown** and **Copy agent prompt** controls.

For configuration fields, use `japka config schema` with the binary you will deploy. The [online JSON Schema](https://japka.org/generated/config.schema.json) tracks the repository’s main branch.

### Review an agent’s configuration change

Compare the active configuration with the agent’s proposal before approving it.

```sh
japka config plan active.json candidate.json --json
```

When an agent proposes adding a route, the plan shows its host, path prefix, and backends, along with how many existing routes stay in place. On Unix, a trusted deploy job can reload the approved file, check the response from `/api/`, and restore the previous file if the check fails. [Try the walkthrough](https://japka.org/docs/config-review/)

## Port an NGINX deployment

Translate an `nginx -T` dump into a candidate configuration, review the reported differences, and compare responses before switching traffic. [NGINX migration guide](https://japka.org/docs/migration/)

## Performance on an M4 Mac mini with 16 GB RAM

Japka 0.3.0 served 4 KiB HTTP/1.1 responses on native macOS with 64 concurrent users. These are medians from three loopback runs using the default upstream client.

| Workload | Requests/s | p95 latency |
| --- | ---: | ---: |
| Static file GET | 139,020 | 0.564 ms |
| Proxy GET | 76,033 | 0.988 ms |

[Benchmark setup and raw measurements](https://japka.org/docs/performance/#native-macos-and-apple-containers)

[Documentation](https://japka.org/docs/) · [MIT license](LICENSE)
