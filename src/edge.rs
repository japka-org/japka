use axum::{
    Router,
    body::{Body, Bytes, HttpBody},
    extract::ConnectInfo,
    http::{
        Method, Request, Response, StatusCode,
        header::{ALT_SVC, CONTENT_LENGTH},
    },
};
use bytes::Buf;
use futures_util::FutureExt;
use http_body_util::{BodyExt, StreamBody};
use hyper_util::{
    rt::{TokioExecutor, TokioIo},
    service::TowerToHyperService,
};
use std::{collections::HashSet, io, path::Path, sync::Arc, time::Duration};
use tokio::net::TcpListener;
use tokio_rustls::rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
use tokio_rustls::{TlsAcceptor, rustls};
use tower::{ServiceBuilder, ServiceExt};

const HEADER_READ_TIMEOUT: Duration = Duration::from_secs(15);
mod http1;
const MAX_H2_STREAMS: u32 = 256;
const MAX_H3_HEADER_BYTES: u64 = 64 * 1024;

pub(crate) fn h2_builder() -> hyper::server::conn::http2::Builder<TokioExecutor> {
    let mut builder = hyper::server::conn::http2::Builder::new(TokioExecutor::new());
    builder.max_concurrent_streams(MAX_H2_STREAMS);
    builder
}

#[derive(Clone)]
pub struct NegotiatedSni(pub Option<String>);

pub struct Credentials {
    tcp: TlsAcceptor,
    quic: Arc<quinn::ServerConfig>,
    pub named_hosts: Arc<HashSet<String>>,
}

use rustls::{
    server::{ClientHello, ResolvesServerCert, ResolvesServerCertUsingSni},
    sign::CertifiedKey,
};

#[derive(Debug)]
struct Certificates {
    default: Arc<CertifiedKey>,
    named: ResolvesServerCertUsingSni,
    wildcards: Vec<(String, Arc<CertifiedKey>)>,
}

impl ResolvesServerCert for Certificates {
    fn resolve(&self, hello: ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        let wildcard = hello
            .server_name()
            .and_then(|host| {
                self.wildcards
                    .iter()
                    .find(|(pattern, _)| wildcard_certificate_matches(pattern, host))
            })
            .map(|(_, key)| key.clone());
        self.named
            .resolve(hello)
            .or(wildcard)
            .or_else(|| Some(self.default.clone()))
    }
}

fn wildcard_certificate_matches(pattern: &str, host: &str) -> bool {
    let suffix = &pattern[1..];
    crate::routing::host_matches(pattern, host) && !host[..host.len() - suffix.len()].contains('.')
}

impl Credentials {
    pub(crate) fn has_host(&self, host: &str) -> bool {
        self.named_hosts.contains(host)
            || self.named_hosts.iter().any(|pattern| {
                pattern.starts_with("*.") && wildcard_certificate_matches(pattern, host)
            })
    }
}

fn load_key(certificate: &Path, key: &Path) -> io::Result<CertifiedKey> {
    let certs = CertificateDer::pem_file_iter(certificate)
        .map_err(|e| io::Error::other(format!("TLS certificate ({}): {e}", certificate.display())))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| {
            io::Error::other(format!("TLS certificate ({}): {e}", certificate.display()))
        })?;
    let parsed_key = PrivateKeyDer::from_pem_file(key)
        .map_err(|e| io::Error::other(format!("TLS key ({}): {e}", key.display())))?;
    CertifiedKey::from_der(certs, parsed_key, &rustls::crypto::ring::default_provider()).map_err(
        |e| {
            io::Error::other(format!(
                "TLS certificate/key ({}, {}): {e}",
                certificate.display(),
                key.display()
            ))
        },
    )
}

pub fn credentials(
    cert: &Path,
    key: &Path,
    base: &Path,
    hosts: Vec<crate::reload::HostCertificate>,
) -> io::Result<Credentials> {
    let default = Arc::new(load_key(cert, key)?);
    let mut named = ResolvesServerCertUsingSni::new();
    let mut names = HashSet::new();
    let mut wildcards = Vec::new();
    for host in hosts {
        let name = crate::routing::validate_host_pattern(&host.host, "TLS host")?;
        if !names.insert(name.clone()) {
            return Err(io::Error::other(format!("duplicate TLS hostname: {name}")));
        }
        let key = load_key(&base.join(host.cert), &base.join(host.key))?;
        if let Some(suffix) = name.strip_prefix("*.") {
            let mut validator = ResolvesServerCertUsingSni::new();
            for label in ["jpm-wildcard-check-a", "jpm-wildcard-check-b"] {
                validator
                    .add(&format!("{label}.{suffix}"), key.clone())
                    .map_err(|e| io::Error::other(format!("TLS host {name}: {e}")))?;
            }
            wildcards.push((name, Arc::new(key)));
        } else {
            named
                .add(&name, key)
                .map_err(|e| io::Error::other(format!("TLS host {name}: {e}")))?;
        }
    }
    wildcards.sort_by_key(|(name, _)| std::cmp::Reverse(name.len()));
    let mut config = rustls::ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .map_err(io::Error::other)?
    .with_no_client_auth()
    .with_cert_resolver(Arc::new(Certificates {
        default,
        named,
        wildcards,
    }));
    config.alpn_protocols = vec![b"h3".to_vec()];
    let quic = quinn::crypto::rustls::QuicServerConfig::try_from(config.clone())
        .map_err(io::Error::other)?;
    let quic = Arc::new(quinn::ServerConfig::with_crypto(Arc::new(quic)));
    config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    Ok(Credentials {
        tcp: TlsAcceptor::from(Arc::new(config)),
        quic,
        named_hosts: Arc::new(names),
    })
}

pub fn redirect_from_env(app: crate::PlainApp) -> io::Result<crate::PlainApp> {
    use axum::http::uri::Authority;
    use axum::{
        extract::State,
        middleware::{self, Next},
        response::{IntoResponse, Redirect},
    };
    let target = match crate::settings::var("JAPKA_HTTPS_REDIRECT") {
        Err(std::env::VarError::NotPresent) => return Ok(app),
        value => value.map_err(|e| io::Error::other(format!("JAPKA_HTTPS_REDIRECT: {e}")))?,
    };
    let authority: Authority = target
        .parse()
        .map_err(|e| io::Error::other(format!("JAPKA_HTTPS_REDIRECT: {e}")))?;
    if authority.host().is_empty()
        || target.contains(['@', '%', '\\'])
        || (target.len() != authority.host().len() && authority.port_u16().is_none())
    {
        return Err(io::Error::other(
            "JAPKA_HTTPS_REDIRECT needs a public host and optional port",
        ));
    }
    async fn redirect(
        State(target): State<Authority>,
        req: axum::extract::Request,
        next: Next,
    ) -> axum::response::Response {
        if req
            .extensions()
            .get::<crate::policy::SecureTransport>()
            .is_some()
        {
            return next.run(req).await;
        }
        let path = req.uri().path_and_query().map_or("/", |v| v.as_str());
        if !path.starts_with('/') {
            return crate::error_page(StatusCode::BAD_REQUEST);
        }
        Redirect::permanent(&format!("https://{target}{path}")).into_response()
    }
    Ok(app.with_middleware(|router| {
        router.layer(middleware::from_fn_with_state(authority, redirect))
    }))
}

pub async fn serve(address: &str, app: Router, live: crate::reload::Live) -> io::Result<()> {
    let tcp = TcpListener::bind(address).await?;
    let local = tcp.local_addr()?;
    let tls = || {
        live.borrow()
            .tls
            .clone()
            .expect("TLS listener always has credentials")
    };
    let mut updates = live.clone();
    let endpoint = quinn::Endpoint::server((*tls().quic).clone(), local)?;
    let alt = format!("h3=\":{}\"", local.port())
        .parse::<axum::http::HeaderValue>()
        .map_err(io::Error::other)?;
    let app = app.layer(axum::Extension(crate::policy::SecureTransport));
    let app = app.layer(axum::middleware::map_response(
        move |mut res: axum::response::Response| {
            res.headers_mut().insert(ALT_SVC, alt.clone());
            async move { res }
        },
    ));
    eprintln!("Japka listening on https://{local} (HTTP/1.1, HTTP/2 and HTTP/3)");
    loop {
        tokio::select! {
            // Quinn consults the endpoint configuration for initial packet handling.
            // Keep it current and release its reference to the previous private key.
            Ok(()) = updates.changed(), if cfg!(unix) => {
                endpoint.set_server_config(Some((*tls().quic).clone()));
            }
            incoming = endpoint.accept() => {
                let Some(incoming) = incoming else { return Err(io::Error::other("QUIC endpoint closed")); };
                let app = app.clone();
                let Ok(connecting) = incoming.accept_with(tls().quic.clone()) else { continue };
                tokio::spawn(async move {
                    let Ok(conn) = connecting.await else {return};
                    if let Err(error) = serve_h3(conn, app).await { eprintln!("HTTP/3 connection: {error}"); }
                });
            }
            incoming = tcp.accept() => {
                let (stream, peer) = match incoming {
                    Ok(accepted) => accepted,
                    Err(error) if crate::plain::is_transient_accept_error(&error) => continue,
                    Err(error) => {
                        eprintln!("TLS accept error: {error}");
                        tokio::time::sleep(Duration::from_millis(50)).await;
                        continue;
                    }
                };
                tokio::spawn(serve_tcp(stream, peer, tls().tcp.clone(), app.clone()));
            }
        }
    }
}

async fn serve_tcp(
    stream: tokio::net::TcpStream,
    peer: std::net::SocketAddr,
    tls: TlsAcceptor,
    app: Router,
) {
    if let Err(error) = stream.set_nodelay(true) {
        eprintln!("TCP_NODELAY for {peer}: {error}");
    }
    let Ok(Ok(mut stream)) =
        tokio::time::timeout(Duration::from_secs(10), tls.accept(stream)).await
    else {
        return;
    };
    let sni = NegotiatedSni(
        stream
            .get_ref()
            .1
            .server_name()
            .map(|name| name.to_ascii_lowercase()),
    );
    let h2 = stream.get_ref().1.alpn_protocol() == Some(b"h2");
    let service = ServiceBuilder::new()
        .map_request(move |mut req: Request<_>| {
            let extensions = req.extensions_mut();
            extensions.insert(ConnectInfo(peer));
            extensions.insert(sni.clone());
            req
        })
        .map_response(normalize_headers)
        .service(app.into_service::<hyper::body::Incoming>());
    let service = TowerToHyperService::new(service);
    let result: Result<(), Box<dyn std::error::Error + Send + Sync>> = if h2 {
        h2_builder()
            .serve_connection(TokioIo::new(stream), service)
            .await
            .map_err(Into::into)
    } else {
        match Box::pin(http1::shortcut(&mut stream, &service)).await {
            Ok(Some(deadline)) => http1::full_builder(deadline)
                .serve_connection(TokioIo::new(stream), service)
                .with_upgrades()
                .await
                .map_err(Into::into),
            Ok(None) => Ok(()),
            Err(error) => Err(error),
        }
    };
    if let Err(error) = result {
        eprintln!("HTTPS connection from {peer}: {error}");
    }
}

async fn serve_h3(conn: quinn::Connection, app: Router) -> Result<(), h3::error::ConnectionError> {
    let sni = conn
        .handshake_data()
        .and_then(|data| data.downcast::<quinn::crypto::rustls::HandshakeData>().ok())
        .and_then(|data| data.server_name)
        .map(|name| name.to_ascii_lowercase());
    let mut server = h3::server::builder()
        .max_field_section_size(MAX_H3_HEADER_BYTES)
        .build(h3_quinn::Connection::new(conn.clone()))
        .await?;
    while let Some(resolver) = server.accept().await? {
        // Read remote_address() per request so QUIC connection migration cannot
        // bypass ALLOW_IPS, DENY_IPS, RATE_LIMIT, or accurate access logging.
        let peer = conn.remote_address();
        let app = app.clone();
        let sni = NegotiatedSni(sni.clone());
        tokio::spawn(async move {
            let Ok((mut request, stream)) = resolver.resolve_request().await else {
                return;
            };
            request.extensions_mut().insert(ConnectInfo(peer));
            request.extensions_mut().insert(sni);
            if let Err(error) = h3_request(request, stream, app).await {
                eprintln!("HTTP/3 stream: {error}");
            }
        });
    }
    Ok(())
}

// Axum infers a zero content length from empty bodies. On a 304 that
// field would describe the selected representation, and on a 204 it is forbidden.
fn normalize_headers(mut res: axum::response::Response) -> axum::response::Response {
    use axum::http::{StatusCode, header::CONTENT_LENGTH};
    if matches!(
        res.status(),
        StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED
    ) {
        res.headers_mut().remove(CONTENT_LENGTH);
    }
    res
}

struct RequestBody(h3::server::RequestStream<h3_quinn::RecvStream, Bytes>);

impl Drop for RequestBody {
    fn drop(&mut self) {
        // A handler can answer without polling its request body. Tell the
        // client the upload is no longer needed using HTTP/3's success code.
        self.0.stop_sending(h3::error::Code::H3_NO_ERROR);
    }
}

async fn h3_request(
    request: Request<()>,
    stream: h3::server::RequestStream<h3_quinn::BidiStream<Bytes>, Bytes>,
    app: Router,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let (mut send, recv) = stream.split();
    let mut recv = RequestBody(recv);
    let request_body = if request
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        == Some("0")
    {
        Body::empty()
    } else {
        // Non-blocking poll detects bodyless GET/HEAD requests that already
        // closed the receive stream (FIN on HEADERS), enabling proxy caching
        // and failover without stalling uploads.
        let first = recv.0.recv_data().now_or_never();
        match first {
            Some(Ok(None)) => Body::empty(),
            first => {
                let frames = async_stream::try_stream! {
                    let mut recv = recv;
                    if let Some(mut data) = first.transpose()?.flatten() {
                        yield hyper::body::Frame::data(data.copy_to_bytes(data.remaining()));
                    }
                    while let Some(mut data) = recv.0.recv_data().await? {
                        yield hyper::body::Frame::data(data.copy_to_bytes(data.remaining()));
                    }
                    if let Some(trailers) = recv.0.recv_trailers().await? {
                        yield hyper::body::Frame::trailers(trailers);
                    }
                };
                fn body<S>(frames: S) -> Body
                where
                    S: futures_util::Stream<
                            Item = Result<hyper::body::Frame<Bytes>, h3::error::StreamError>,
                        > + Send
                        + 'static,
                {
                    Body::new(StreamBody::new(frames))
                }
                body(frames)
            }
        }
    };
    let is_head = request.method() == Method::HEAD;
    let response = app.oneshot(request.map(|_| request_body)).await?;
    let mut response = normalize_headers(response);
    if !response.headers().contains_key(axum::http::header::DATE) {
        let date = httpdate::fmt_http_date(std::time::SystemTime::now());
        response
            .headers_mut()
            .insert(axum::http::header::DATE, date.parse()?);
    }
    let status = response.status();
    let bodyless_status = status.is_informational()
        || matches!(status, StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED);
    if is_head
        && !bodyless_status
        && !response.headers().contains_key(CONTENT_LENGTH)
        && let Some(length) = response.body().size_hint().exact()
    {
        response.headers_mut().insert(CONTENT_LENGTH, length.into());
    }
    let (parts, mut body) = response.into_parts();
    send.send_response(Response::from_parts(parts, ())).await?;
    if is_head || bodyless_status {
        send.finish().await?;
        return Ok(());
    }
    while let Some(frame) = body.frame().await {
        let frame = frame.inspect_err(|_| {
            send.stop_stream(h3::error::Code::H3_INTERNAL_ERROR);
        })?;
        match frame.into_data() {
            Ok(data) => send.send_data(data).await?,
            Err(frame) => {
                if let Ok(trailers) = frame.into_trailers() {
                    send.send_trailers(trailers).await?;
                    break;
                }
            }
        }
    }
    send.finish().await?;
    Ok(())
}
