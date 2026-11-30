# Virtual hosts and load balancing

`UPSTREAMS` configures the default `/api/` pool. Use `JAPKA_ROUTES` when a single listener needs to serve multiple applications. From a working directory with a `public/` site or an explicit `DOCUMENT_ROOT`, this configuration sends one virtual host to a documentation service and gives every other host a shared store route.

```sh
export JAPKA_ROUTES='[
  {"host":"docs.example","prefix":"/","upstreams":["127.0.0.1:9010"]},
  {"prefix":"/store/","upstreams":["127.0.0.1:9020","127.0.0.1:9021"]}
]'
export JAPKA_HTTP_BALANCE=least_connections
japka
```

Route hosts accept exact names and leading wildcards such as `*.example.test`. Exact hosts take priority, followed by the longest wildcard suffix, then routes without a host. Within each group the longest matching path prefix wins. A wildcard route can match multiple subdomain labels and does not match the bare suffix. Host matching ignores case, the request authority’s port, and one trailing DNS dot. The same rules apply to named sites, managed host policies and named-certificate checks. Prefixes start and end with a slash and match the normalized incoming URI path (requests containing `..` traversal segments are rejected with 400). Japka forwards the original path and query and serves files from the matching site root (or `DOCUMENT_ROOT` for an unmatched host) when no proxy rule matches. Duplicate host/prefix pairs, empty pools, and prefixes containing `?` or `#` fail startup. If both variables are set, Japka adds `UPSTREAMS` as a host-independent `/api/` route alongside the JSON rules. Defining the same host-independent prefix in `JAPKA_ROUTES` then creates a duplicate. When the configuration file supplies a `routes` array, it replaces both environment settings. With no configured proxy routes, all paths go to the static handler. To add a file-defined route while preserving inherited routes, see the [review example](config-review.md#add-a-route-and-keep-inherited-routes).

Bare upstream addresses and `http://` URLs use plaintext HTTP/1.1. HTTPS upstreams also use HTTP/1.1 over TLS. By default, Japka sends the selected upstream's configured hostname and explicit port in the `Host` header for both protocols.

Write route prefixes in their normalized form, without repeated slashes or dot segments. Configuration validation rejects prefixes that would never match a normalized request path.

Percent-encoded letters, digits, and `-._~` match the same routes as their literal forms. Japka returns HTTP 400 if interpreting an encoded slash or a backslash as a separator would select a different destination. Parent-directory segments in paths selected for proxying also return 400, including when percent encoded. Accepted proxy requests retain their original path and query, including encodings used by the backend application.

When upgrading from Japka 0.4.3 or earlier, update any plaintext backend that requires the literal `Host: backend` to accept its configured upstream authority (for example, `orders.internal:8080`). This also applies to the backend’s health endpoint.

The default, `JAPKA_HTTP_BALANCE=round_robin`, rotates through equal-weight upstreams. Least connections counts outstanding proxied HTTP requests, including response bodies in flight. It selects the least busy peer and rotates ties. The plain listener and encrypted transports share pool state. With active checks enabled, selection skips unhealthy peers. By default each forwarded request selects one peer. Upstream TCP connection establishment times out after five seconds. A transport error before the upstream response headers arrive returns 502. If those headers take more than 60 seconds, Japka returns 504. Once the headers arrive, Japka streams the response body.

## Forward the public host

Set `"preserve_host": true` on a route when the application needs the public hostname to select a virtual host or build a redirect. Japka forwards the validated incoming authority, including any explicit port, as the upstream HTTP `Host`. Only the matching route controls this header. Set the flag on each prefix that needs it, including custom locations.

For example, with a backend on port 9001 that echoes its `Host` header, start Japka from a directory containing `public/`.

```sh
export JAPKA_ROUTES='[
  {"host":"app.example","prefix":"/","upstreams":["127.0.0.1:9001"],"preserve_host":true},
  {"host":"app.example","prefix":"/internal/","upstreams":["127.0.0.1:9001"]}
]'
japka
```

From another shell, both requests return 200. The first response body is `app.example:8080`. The longer `/internal/` route uses the default and returns `127.0.0.1:9001`.

```sh
curl --noproxy '*' --resolve app.example:8080:127.0.0.1 http://app.example:8080/
curl --noproxy '*' --resolve app.example:8080:127.0.0.1 http://app.example:8080/internal/
```

The same flag works in the `routes` array in `JAPKA_CONFIG`. With preservation enabled, a retry forwards the same incoming authority to the next peer. When the flag is false or omitted, each attempt sends its selected peer's authority. Requests without an incoming authority and HTTP health probes always use the selected peer's authority. The upstream URL determines the connection destination, TLS server name and certificate verification in both modes.

## How a request reaches its destination

In this example, Japka serves the homepage from disk. Each request under `/api/` goes to one available application backend.

```mermaid
flowchart TD
    accTitle: Japka routes two example HTTP requests
    accDescr: A home page request reads a file. An API request goes to one of two application backends.
    client[Browser] --> japka[Japka]
    japka -->|GET /| disk["public/index.html"]
    japka -->|GET /api/items| pool[Backend pool]
    pool --> api1[App A]
    pool --> api2[App B]
```

## Security considerations

- **Forwarding headers**: Japka does not inject or strip `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Real-IP`, or `Forwarded`. Do not rely on client-supplied forwarding headers in backends unless an upstream edge proxy sanitizes them.
- **No built-in authentication or request body size limit**: Enforce authentication and upload size limits at the backend or an upstream gateway.
- **Host validation**: Japka returns HTTP 400 for duplicate `Host` headers, userinfo or an invalid port in the authority, or a disagreement between the URI authority and `Host`. Accepted hosts are bracketed IPv6 literals or dot-separated labels made of ASCII letters, digits, hyphens, and underscores. Empty labels and percent-encoded hostnames receive HTTP 400.
- Japka appends a `Via` entry with the incoming HTTP version and a process-specific pseudonym. If a request comes back through the same instance, Japka returns HTTP 508 before attempting another upstream connection.
- Japka decrements `Max-Forwards` on proxied OPTIONS and TRACE requests, forwarding at most 255. At zero it answers OPTIONS locally with 204 and TRACE with 501. Repeated or malformed counts receive 400.
- **Proxy response trailers.** Japka strips connection-scoped fields, including names listed in the upstream response’s `Connection` header. It also drops fields such as `Content-Length`, `Host`, `Cache-Control`, and `WWW-Authenticate` from trailers. End-to-end metadata such as content digests can pass through.

## Upstream HTTPS and mutual TLS

Set an HTTPS URL in either upstream list. For example, `UPSTREAMS=https://orders.internal:8443` verifies the server certificate against the system trust store and the hostname in the URL. Set `JAPKA_UPSTREAM_CA` to a PEM bundle to use a private trust store instead. Set both `JAPKA_UPSTREAM_CERT` and `JAPKA_UPSTREAM_KEY` to present a client certificate chain and matching private key. These settings apply to every HTTPS upstream in the process. Use separate processes for backends requiring different client identities. Mount private keys as read-only secrets. When Japka rebuilds HTTPS pools during a [graceful reload](reload.md), it rereads upstream trust and client certificate files from their configured paths.

## HTTP/1.1 client disconnects

Japka watches for a reset while waiting for upstream headers or a streaming proxy response, including on plaintext listeners with direct file delivery. A clean read half-close lets accepted requests finish. The observer reads ahead at most 8 KiB. If pipelined input fills that buffer, a later reset may go undetected until the active response makes progress.

## Connection failover

Set `"failover":true` on an individual route in `JAPKA_ROUTES` or the reload file. For example:

```json
{"routes":[{"prefix":"/api/","upstreams":["127.0.0.1:9001","127.0.0.1:9002"],"failover":true}]}
```

When establishing the upstream connection fails for a GET or HEAD whose body is already known to be empty, Japka can try one different eligible peer. Both attempts share the 60-second header deadline and use the configured balancing policy. Requests with bodies, writes and WebSocket upgrades get one attempt. A backend HTTP response, a timeout or an error after connection establishment does not trigger failover. The access log identifies the last attempted peer.

Each route’s HTTP client keeps up to 64 idle connections per upstream scheme and authority, shared across request methods. Idle connections expire after 90 seconds. If a reused connection closes before the request is sent, the HTTP client can retry it. If the backend receives the request and disconnects before sending response headers, Japka returns a gateway error. An accepted reload gives the new route its own pool.

## WebSockets

HTTP/1.1 WebSocket requests use the same host and path rules, access policies and upstream selection as other proxy requests. Clients can connect with `ws://` on the plain listener or `wss://` on the TLS listener. Configure the upstream as a bare address, an `http://` URL or an `https://` URL. The upstream receives the WebSocket handshake over HTTP/1.1, and Japka relays traffic in both directions after a successful upgrade. Upgrade requests bypass the response cache. Least-connections balancing counts an upgraded connection for the lifetime of the tunnel. An established tunnel keeps its upstream through a configuration reload.

For example, start Japka with `UPSTREAMS=127.0.0.1:9001` when a WebSocket application serves `/api/live` on port 9001. A browser can then open `new WebSocket("ws://127.0.0.1:8080/api/live")`. Use `wss://` with a trusted certificate for an HTTPS site.

## Reloadable HTTP pool settings

The optional `proxy` object in `JAPKA_CONFIG` controls all HTTP upstream pools. For example, this file inherits existing routes, selects the least busy healthy peer, and sends an HTTP GET to each backend’s `/ready` endpoint every five seconds after the preceding probe completes.

```json
{
  "proxy": {
    "balance": "least_connections",
    "health_interval_secs": 5,
    "health_path": "/ready"
  }
}
```

| File field | Accepted values | Fallback when omitted |
| --- | --- | --- |
| `proxy.balance` | `"round_robin"` or `"least_connections"` | `JAPKA_HTTP_BALANCE`, then round robin |
| `proxy.health_interval_secs` | Integer from 0 through 4294967295 seconds. Zero disables probes. | `JAPKA_HEALTH_INTERVAL_SECS`, then 0 |
| `proxy.health_path` | HTTP path starting with `/`, optionally with a query, or `null` | `JAPKA_HEALTH_PATH`, then TCP probes when the interval is positive |

Each field inherits independently. A null balance or interval also inherits its startup setting. A null **path** explicitly clears an inherited HTTP path. Use `{"proxy":{"health_path":null}}` to switch back to TCP while keeping a positive inherited interval. To disable probes even when a startup HTTP path is set, use `{"proxy":{"health_interval_secs":0,"health_path":null}}`.

Stage the candidate next to the active file and inspect `japka config plan active.json candidate.json --json`. On Unix, a successful reload creates new pools and probes. Each peer starts eligible until its first probe finishes. In-flight requests finish on their original pool. A rejected candidate leaves the previous policy in service. On Windows, restart Japka to apply the file. [Review and apply a change](config-review.md)

## Active health checks

Set `JAPKA_HEALTH_INTERVAL_SECS` to a positive whole number of seconds to enable a TCP connection probe for each backend in each HTTP pool. The default is 0 (disabled). Set `JAPKA_HEALTH_PATH=/ready` (must start with `/`, and requires a positive `JAPKA_HEALTH_INTERVAL_SECS`) to use an HTTP GET over the configured transport instead. A 2xx response marks the backend healthy. The probe times out after two seconds and the next interval starts after the probe completes. Each backend starts eligible and the first probe runs immediately. One failed check removes a backend from selection and one successful check restores it. Both balancing modes return 503 when all peers are unhealthy. Enable per-route failover to permit one alternate peer after a connection error. Use an HTTP readiness endpoint when TLS verification or application readiness should determine eligibility.

## Per-host static sites

Set `JAPKA_CONFIG` to a JSON file containing an optional `sites` array. For example, this configuration serves two independent builds on the same listener.

```json
{"sites":[{"host":"app.example","root":"build/app"},{"host":"docs.example","root":"build/docs"}]}
```

Proxy routes take precedence. For remaining requests, Japka matches the exact hostname case-insensitively and ignores the port. Unknown hosts use `DOCUMENT_ROOT`. Paths in the array resolve relative to the configuration file. Each site has its own immutable asset cache and entry limit. On Unix, SIGHUP publishes new roots and fresh site caches together with routes and TLS credentials. On Windows, restart the service. A missing directory or duplicate hostname rejects the entire candidate. Configure [per-host certificates](edge.md#per-host-certificates) separately for TLS clients.
