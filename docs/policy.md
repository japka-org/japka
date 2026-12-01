# HTTP policies

These environment settings apply to the HTTP listeners. All settings below default to disabled. TCP and UDP stream listeners use their own transport settings. [Stream listeners](streams.md)

| Setting | Behavior |
| --- | --- |
| `ALLOW_IPS` | Comma-separated IPv4 or IPv6 addresses and CIDR networks. A nonempty list requires a matching peer address. |
| `DENY_IPS` | Comma-separated addresses and networks. A matching entry returns HTTP 403 even if the allow list also matches. |
| `RATE_LIMIT` | Maximum requests per second per peer IP, in process-local fixed one-second windows. A zero value disables the limit. Excess requests receive HTTP 429 with `Retry-After: 1`. |
| `COMPRESS` | Set to `1` to enable negotiated gzip or `0` to disable it. |
| `CACHE_COALESCE` | Set to `1` with a positive `CACHE_TTL` to combine simultaneous eligible misses for the same cache key. |
| `JAPKA_ACCESS_LOG` | Set to `1` to log HTTP requests as JSON on stderr or `0` to disable. [Record fields](#access-logging) |
| `CACHE_TTL` | Maximum time in seconds Japka will keep eligible upstream responses. A zero value disables caching. |

Access and rate policies use the connected peer IP. IPv4-mapped IPv6 addresses (both connected peers and configured `ALLOW_IPS` / `DENY_IPS` rules) are normalized to IPv4. Rate-limit accounting buckets IPv6 peers by `/64` prefix. Forwarded address headers have no effect. The access check runs before HTTPS redirects and rate limiting, and static requests, proxy requests and cache hits share the same per-peer limit. The limiter tracks up to 16,384 distinct keys per window and returns HTTP 429 to further untracked addresses until the next window.

Gzip uses Tower HTTP negotiation and predicates. It skips HEAD, partial content, existing content encodings, responses marked `Cache-Control: no-transform`, and responses with integrity digests. Japka weakens strong ETags when it applies gzip. Responses eligible for compression include `Vary: Accept-Encoding`. On Linux and Windows, setting `COMPRESS=1` selects buffered static delivery across the plaintext listener, including requests for identity encoding. The sendfile / TransmitFile path and immutable asset cache require compression to be disabled. [Static file settings](static-io.md)

## Proxy cache

Only bodyless GET requests with an ordinary set of request headers can use the cache. The allowlist is `Host`, `Accept`, `Accept-Encoding`, `Accept-Language`, and `User-Agent`. Authorization, cookies, conditional headers, ranges, forwarding headers, and application-specific headers bypass caching. If a request or upstream response uses `Connection` to remove an application or representation header, Japka bypasses the shared cache for that exchange. The key includes path and query, URI authority where present, transport security, and the values of the allowed request headers.

An upstream response opts in with `Cache-Control: public, max-age=N` or `Cache-Control: public, s-maxage=N`. When both ages are present the shared age takes precedence. Extra cache-control directives, `Set-Cookie`, `Vary`, pre-encoded responses, and partial responses bypass storage. Only HTTP 200 responses with a known body length between one byte and 64 KiB are eligible. The implementation caps the request key and response metadata at 8 KiB each. Responses carrying `WWW-Authenticate` or `Trailer` also bypass storage. Japka counts the time spent waiting for upstream headers toward the response’s age, accounts for upstream `Age` and `Date`, and serves cache hits with the updated `Age`. Keep this disabled for upstreams that emit publicly cacheable headers on responses that vary by an unkeyed input.

The cache retains up to 256 entries, evicting the oldest when full, and buffers copies of up to 16 eligible response streams concurrently. A fill stores the copy when the fixed-length upstream body finishes. Compression runs after cache lookup, so the stored representation is the upstream identity body. Entries and expiry are process-local.

When a POST, PUT, DELETE or other unsafe request returns a 2xx or 3xx status, Japka evicts all cached variants with the same normalized path and query. Invalidation groups equivalent URI spellings, including percent-encoded unreserved characters and encoded path separators. Cache hits still require the original request target to match. A GET already in progress for that target can finish serving its client, but its response cannot repopulate the cache. Fills for other targets continue normally. A rejected write leaves cached responses available.

Japka tracks up to 16 distinct pending cache keys, including requests waiting for upstream headers. While all slots are occupied, a miss for a new key goes to the upstream and bypasses storage. Later misses can fill the cache once a slot opens.

With coalescing disabled, concurrent misses for the same tracked key fetch independently. With coalescing enabled, followers for a tracked key wait at most two seconds and check the cache again. If the response is private, the leader disconnects, the entry is invalidated, or the wait expires without a valid cached response, each follower can fetch independently. Only a complete, publicly cacheable response is shared.

## Access logging

Start Japka with `JAPKA_ACCESS_LOG=1` to write one JSON record to stderr when the HTTP handler returns response headers. The default is off. Select records with `event` equal to `access` to distinguish them from startup and reload messages.

For example, a failed backend connection can produce this record:

```json
{"event":"access","unix_ms":1795712400000,"client_ip":"127.0.0.1","method":"GET","host":"app.example","path":"/api/orders","status":502,"header_latency_us":317,"upstream":"127.0.0.1:9001"}
```

`unix_ms` is the time the handler returned the response headers. `client_ip` is the canonicalized connected peer IP, and `host` is the request hostname without its port. `upstream` identifies the authority used for a backend attempt. Static responses, proxy cache hits, and policy rejections have a null upstream. The path excludes the query string. Header latency excludes subsequent response-body transfer and WebSocket tunnel lifetime. Records are queued to a dedicated background stderr writer so a slow log consumer does not block request workers.

When a TLS failure reported by Rustls on the final upstream attempt causes Japka to return 502, the record adds an `upstream_tls_error` string. It reports a reason such as `certificate issuer is not trusted` or `certificate does not match the upstream hostname`. The client receives the standard 502 page.
