# HTTPS, HTTP/2 and HTTP/3

Set `TLS_LISTEN` to enable HTTPS. Supply the certificate and key through `TLS_CERT` and `TLS_KEY`, or in the `tls` section of `JAPKA_CONFIG`. Japka reads a PEM certificate chain (leaf first) and matching PEM private key at startup. On Unix, send SIGHUP after replacing the files to rotate the certificate for new handshakes. See [graceful reloads](reload.md). The cleartext listener on `LISTEN` (default `127.0.0.1:8080` natively, or `127.0.0.1:$PORT` when `PORT` is set; `0.0.0.0:8080` in containers) remains active and cannot be disabled; set `JAPKA_HTTPS_REDIRECT` to redirect plaintext traffic to HTTPS.

Japka serves HTTPS over TCP with TLS 1.2 and TLS 1.3, negotiating HTTP/2 or HTTP/1.1 through ALPN. The listener uses the default certificate chain for missing or unmatched SNI and accepts clients without a client certificate. TCP TLS handshakes have a 10-second deadline, TLS HTTP/1.1 header reads have a 15-second deadline, and HTTP/2 permits up to 256 concurrent streams per connection. Requests targeting a hostname configured in `tls.hosts` over a connection with a different or missing SNI return HTTP 421 Misdirected Request.

On Linux, macOS and Windows, HTTP Kit with quiche serves HTTP/3 over UDP on the same `TLS_LISTEN` port when the listener uses a single default certificate. Make that port reachable over both transports and preserve the UDP port advertised in `Alt-Svc`. Named certificates and managed host TLS use TCP HTTPS only. The same fallback applies on platforms without quiche support. Japka sets `Alt-Svc` on HTTPS responses when its HTTP/3 listener is ready and removes the header from fallback responses, including proxied responses.

HTTP/3 caps header sections at 64 KiB and uses the same router as the TCP transports. Access rules and logging use the live QUIC peer address. The listener advertises that clients should reconnect after an intentional network change.

Closing the QUIC connection cancels in-flight proxied requests. With HTTP Kit 0.6.2, resetting just one HTTP/3 stream can leave a stalled upstream response open while the QUIC connection stays active.

Eligible HTTP/1.1 downloads can use sendfile on Linux with kTLS. HTTP/2,
HTTP/3, and HTTPS connections without kTLS use buffered file delivery.

HTTPS HTTP/1.1 allows 15 seconds for idle keep-alive and 15 seconds to read a request head. It uses the shared HTTP/1.1 request size and body read limits. [HTTP/1.1 request limits](static-io.md#http11-request-limits)

[Static file settings](static-io.md)

## Redirect plaintext HTTP

Set `JAPKA_HTTPS_REDIRECT=app.example` (or `app.example:8443`) at startup to return 308 from the plaintext HTTP listener. Japka preserves the request path and query. The configured authority supplies the destination even when the client sends a different Host. Japka applies access rules and rate limits to these requests. All hosts redirect to this single public authority. Point it at a working HTTPS endpoint. Leave the setting unset to serve requests over plaintext HTTP.

## Per-host certificates

Add exact DNS names or leading wildcards to `tls.hosts` in the reload file. Each certificate must cover its configured name. Exact SNI names take priority, and a wildcard certificate matches one subdomain label. Paths are relative to the configuration file. For example:

```json
{"tls":{"cert":"default.pem","key":"default.key","hosts":[
  {"host":"app.example","cert":"app.pem","key":"app.key"},
  {"host":"docs.example","cert":"docs.pem","key":"docs.key"}
]}}
```

TCP TLS selects the chain during the handshake using SNI. HTTP Host routing then selects the application or static site. Japka requires a default certificate chain. On Unix, SIGHUP publishes the entire certificate set with routes and site roots. Duplicate names, invalid named certificates or mismatched keys reject the candidate.

## Per-host settings for proxy managers

The reloadable `jpm_hosts` array lets [Japka Proxy Manager](https://github.com/avivgr/japka-proxy-manager) configure HTTPS and HTTP behavior alongside proxy routes. Each entry has a `host` pattern and can enable `tls`, `force_https`, `hsts`, and `hsts_subdomains`. A TLS entry needs a matching entry in `tls.hosts`. Force HTTPS returns 301 and preserves the path and query. To respond without proxying, add an `action` of `{"type":"not_found"}` or a redirect action with `type`, `status`, `target`, and `preserve_path`. `japka config show` and `japka config plan` report these host settings.

Force HTTPS and redirects that preserve the path return HTTP 400 for the asterisk request target used by server-wide OPTIONS.

For ACME HTTP-01, set `JPM_ACME_WEBROOT` to the directory that holds the challenge token files. For Certbot webroot mode, this is the `.well-known/acme-challenge` subdirectory inside the webroot configured in Certbot. Japka serves token requests over HTTP before it applies per-host Force HTTPS. Leave the global `JAPKA_HTTPS_REDIRECT` unset for this setup. When `JPM_ACME_WEBROOT` is set, HTTPS requests also require an opted-in host, a named certificate and a matching SNI name. Use DNS-01 to obtain wildcard certificates.

On the first token lookup that can open the challenge directory, Japka pins that directory for the lifetime of the process. Publish new tokens inside it. If you replace the directory itself, restart Japka to use the replacement. GET and HEAD accept regular files up to 8 KiB. Missing, oversized, and out-of-root targets return HTTP 404.

## Verify HTTPS protocols

With a client that supports each protocol, request a known page on your HTTPS listener. Run the HTTP/3 check on a QUIC-capable listener configured with a single default certificate.
Use its configured hostname so curl verifies the certificate and sends the correct SNI.
For a private certificate authority, add `--cacert /path/to/ca.pem`.

```sh
curl --http2 --fail --silent --show-error --output /dev/null \
  --write-out '%{http_code} HTTP/%{http_version}\n' https://app.example/
curl --http3-only --fail --silent --show-error --output /dev/null \
  --write-out '%{http_code} HTTP/%{http_version}\n' https://app.example/
```

A successful page request prints `200 HTTP/2` or `200 HTTP/3` respectively.

## Kubernetes TLS and HTTP/3

Start with the [HTTP Deployment and Service](deployment.md#kubernetes). Keep `namespace` set to the namespace where you deployed Japka. Create a TLS Secret in the Deployment’s namespace. The patch mounts it
read-only and enables TLS with a single default certificate on TCP and UDP port 8443. Plain HTTP and the TCP
probes continue on 8080. To redirect HTTP clients, set `JAPKA_HTTPS_REDIRECT`
to the public HTTPS authority. [Redirect settings](#redirect-plaintext-http)

```sh
kubectl -n "$namespace" create secret tls japka-tls --cert=./tls/tls.crt --key=./tls/tls.key
kubectl -n "$namespace" patch deployment japka --type=strategic --patch "$(cat <<'PATCH'
spec:
  template:
    spec:
      securityContext:
        fsGroup: 10001
      volumes:
        - name: tls
          secret:
            secretName: japka-tls
            defaultMode: 0440
      containers:
        - name: japka
          env:
            - name: TLS_LISTEN
              value: "0.0.0.0:8443"
            - name: TLS_CERT
              value: "/run/tls/tls.crt"
            - name: TLS_KEY
              value: "/run/tls/tls.key"
          volumeMounts:
            - name: tls
              mountPath: /run/tls
              readOnly: true
PATCH
)"
kubectl -n "$namespace" rollout status deployment/japka
kubectl -n "$namespace" apply -f - <<'SERVICE'
apiVersion: v1
kind: Service
metadata:
  name: japka-tls
spec:
  type: ClusterIP
  selector:
    app: japka
  ports:
    - name: https
      port: 8443
      targetPort: 8443
      protocol: TCP
    - name: http3
      port: 8443
      targetPort: 8443
      protocol: UDP
SERVICE
```

Use the TLS Service from inside the cluster. For external HTTP/3 clients,
use a load balancer or gateway that forwards both transports. Preserve
the advertised QUIC port. `kubectl port-forward` can test HTTPS over TCP.
HTTP/3 needs a route to the UDP port. After the mounted Secret updates, send SIGHUP to each Japka process to rotate its certificate. A Deployment rollout also picks up the new files. [Graceful reloads](reload.md)
