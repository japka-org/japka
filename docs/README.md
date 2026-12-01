# Japka documentation

[Project website](https://japka.org/) · [Browse the published guides](https://japka.org/docs/)

Japka serves static websites, forwards HTTP requests to your applications, and balances traffic across backends.

These guides describe Japka 0.4.6.

## Get running

Let your AI help you set up and configure Japka. Copy this prompt into your AI assistant.

```text
Help me set up Japka. Follow https://japka.org/AGENTS.md and use https://japka.org/llms.txt to find the relevant guides. Inspect this repo and ask what it should serve. Draft the setup, run japka config test, and use japka config plan for changes to an existing file. Show me a request to verify it. Wait for my approval before applying changes or starting Japka.
```

Agents can fetch the [operator instructions](https://japka.org/AGENTS.md) and the [Markdown guide index](https://japka.org/llms.txt) directly.

| Where are you running Japka? | Start here |
| --- | --- |
| On your machine | [Install with Cargo and serve your first page](deployment.md#install-with-cargo) |
| In a container | [Run the published image or mount your own site](deployment.md#docker) |
| In a Kubernetes cluster | [Deploy two replicas and verify the Service](deployment.md#kubernetes) |

## Configure and operate

- [Route requests and balance traffic](routing.md) by hostname or path, add backends, and configure health checks.
- [Review a configuration change](config-review.md) to see what an agent’s proposal would change before approving deployment. [Reload an approved file on Unix](reload.md).
- [Enable HTTPS, HTTP/2, and HTTP/3](edge.md) and configure per-host certificates.
- [Migrate an NGINX configuration](migration.md) and review the differences before switching traffic.

For specialized deployments, see [access policies](policy.md), [static file delivery](static-io.md), and [TCP, UDP, and mail forwarding](streams.md).

## Performance

See the throughput and p95 latency for static files and proxied responses on native macOS and in Apple containers. Run the same workloads with the end-to-end suite. [Benchmark results](performance.md#native-macos-and-apple-containers) · [Run the suite](performance.md#run-the-end-to-end-suite)

## Release Japka

Prepare a version, run the hosted checks, and publish native archives, container images and the optional crate. [Maintainer release guide](releases.md)
