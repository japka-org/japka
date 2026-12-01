# Japka repository map

For changes to Japka, use the [Rust development skill](../.agents/skills/rust-feature-development/SKILL.md) to trace and review the implementation and the [feature acceptance skill](../.agents/skills/japka-feature/SKILL.md) to check what clients and operators observe.

From the checkout root, run the following command with Python 3 and the [Gortex CLI](https://github.com/zzet/gortex/releases) on your path. This workflow was tested with Gortex 0.64.11.

```sh
python3 tools/repo-map.py
```

The command registers this checkout with the local Gortex daemon, waits for indexing, and writes `target/repo-map/japka.graphml`. Open the file in Gephi or yEd. Run the command again to refresh the snapshot. Each linked Git worktree gets its own index. The daemon keeps watching for edits until you run `gortex daemon stop`, which stops indexing for all repositories it serves.

To explore the live index from the checkout root, look up a symbol, then pass its full ID from the result to a callers query.

```sh
gortex query symbol short_request
gortex query callers '<symbol ID>'
```

Use the reported source locations to check ambiguous calls before removing code. For example, `short_request` imports the HTTP dispatcher from [plain.rs](../src/plain.rs). Gortex 0.64.11 also matched the similarly named connection queue method during review.

## Security researchers

Install the role templates in Herdr Core, then run either researcher from the Japka checkout. The Astra role uses Codex in read-only mode. The Neon role uses Antigravity (`agy`) in plan mode. Both follow the [repository audit skill](../.agents/skills/security-audit/SKILL.md).

```sh
mkdir -p ~/.config/herdr-core/templates
cp tools/herdr/*security-researcher.md ~/.config/herdr-core/templates/
hc run --bg --name audit-astra --cwd "$PWD" security-researcher "Review the current revision and report source evidence."
hc run --bg --name audit-neon --cwd "$PWD" neon-security-researcher "Review the current revision and report source evidence."
```

Use `hc wait audit-astra` and `hc wait audit-neon` to follow the reviews. Collect the reports with `hc read audit-astra --lines 120` and `hc read audit-neon --lines 120`. Compare the independent results against the same Git revision before recording findings.

## HTTP request paths

The plaintext listener reads the first bytes to distinguish HTTP/1 from prior-knowledge HTTP/2. The HTTPS listener uses TLS protocol negotiation. An eligible single-certificate configuration also opens a UDP listener for HTTP/3.

```mermaid
flowchart TD
    plain["Plain TCP · plain::serve_socket"] -->|HTTP/1| h1["HTTP Kit HTTP/1"]
    plain -->|HTTP/2 prior knowledge| h2["Hyper HTTP/2"]
    tls["TLS over TCP · edge::serve_tcp"] -->|HTTP/1.1| h1
    tls -->|HTTP/2 via ALPN| h2
    udp["QUIC over UDP"] --> h3["HTTP Kit HTTP/3 with quiche"]
    h1 -->|eligible plaintext GET or HEAD with file regions or on the static listener| short["short_request"]
    h1 -->|buffered primary listener, streaming requests, upgrades or TLS| full["HTTP Kit ServerConnection"]
    short --> plainapp["PlainApp::respond"]
    full -->|plaintext| plainapp
    full -->|HTTPS| router["Axum router and configured middleware"]
    h3 --> router
    h2 --> router
    plainapp -->|GET with direct dispatch enabled| dispatch["Dispatch::handle"]
    plainapp -->|other requests| router
    router --> dispatch
    dispatch --> files["static_io::serve_static"]
    dispatch --> proxy["proxy"]
    proxy --> upstream["Hyper upstream HTTP/1 client"]
```

The diagram follows normal application requests. The router and dispatch can also return redirects, reject a request or apply host policy before serving content.

CI starts its own TLS listener with `python3 checks/edge_routing.py --http3`. To check HTTP framing against an existing loopback fixture with a certificate for `localhost`, use `python3 checks/edge.py --port "$port" --ca "$ca" --path /index.html --file public/index.html`. The fixture must serve that file. The client uses curl with HTTP/2 support, curl_cffi with HTTP/3 support, and aioquic. [Standalone client](../checks/edge.py)
