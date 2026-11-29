#[cfg(any(target_os = "linux", target_os = "macos", windows))]
mod h3_kit;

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
use http_kit_io::{FromStd, Listener, Split, poll::CopyingPoll, tokio::Tokio};
use http_kit_tls::{KernelTls, Mode, TlsAcceptor, rustls};
use hyper_util::{
    rt::{TokioExecutor, TokioIo},
    service::TowerToHyperService,
};
use std::{
    cell::RefCell,
    collections::HashSet,
    fs, io,
    net::SocketAddr,
    path::Path,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use tokio::net::TcpListener;
use tokio_util::compat::FuturesAsyncReadCompatExt;
use tower::{ServiceBuilder, ServiceExt};

pub(crate) const HEADER_READ_TIMEOUT: Duration = Duration::from_secs(15);
const MAX_H2_STREAMS: u32 = 256;
const MAX_H3_HEADER_BYTES: u64 = 64 * 1024;
const KERNEL_RETRY_DELAY: Duration = Duration::from_secs(30);

pub(crate) fn h2_builder() -> hyper::server::conn::http2::Builder<TokioExecutor> {
    let mut builder = hyper::server::conn::http2::Builder::new(TokioExecutor::new());
    builder.max_concurrent_streams(MAX_H2_STREAMS);
    builder
}

#[derive(Clone)]
pub struct NegotiatedSni(pub Option<String>);

tokio::task_local! {
    // http-kit-tls 0.4.2 does not expose the server name after the handshake.
    static TCP_SNI: RefCell<Option<String>>;
}

pub struct Credentials {
    tcp: Arc<rustls::ServerConfig>,
    quic: Arc<quinn::ServerConfig>,
    #[cfg(any(target_os = "linux", target_os = "macos", windows))]
    kit: Option<h3_kit::Identity>,
    pub named_hosts: Arc<HashSet<String>>,
}

#[derive(Clone)]
struct TcpAcceptors {
    user: TlsAcceptor,
    kernel: Option<TlsAcceptor>,
    kernel_retry_at: Arc<Mutex<Option<Instant>>>,
}

use rustls::{
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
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
        let _ = TCP_SNI.try_with(|slot| {
            *slot.borrow_mut() = hello.server_name().map(str::to_ascii_lowercase);
        });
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

fn load_key(certificate: &Path, key: &Path) -> io::Result<(CertifiedKey, Vec<u8>, Vec<u8>)> {
    let chain_pem = fs::read(certificate).map_err(|e| {
        io::Error::other(format!("TLS certificate ({}): {e}", certificate.display()))
    })?;
    let certs = CertificateDer::pem_slice_iter(&chain_pem)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| {
            io::Error::other(format!("TLS certificate ({}): {e}", certificate.display()))
        })?;
    let key_pem =
        fs::read(key).map_err(|e| io::Error::other(format!("TLS key ({}): {e}", key.display())))?;
    let parsed_key = PrivateKeyDer::from_pem_slice(&key_pem)
        .map_err(|e| io::Error::other(format!("TLS key ({}): {e}", key.display())))?;
    let certified =
        CertifiedKey::from_der(certs, parsed_key, &rustls::crypto::ring::default_provider())
            .map_err(|e| {
                io::Error::other(format!(
                    "TLS certificate/key ({}, {}): {e}",
                    certificate.display(),
                    key.display()
                ))
            })?;
    Ok((certified, chain_pem, key_pem))
}

pub fn credentials(
    cert: &Path,
    key: &Path,
    base: &Path,
    hosts: Vec<crate::reload::HostCertificate>,
) -> io::Result<Credentials> {
    let (default, _chain_pem, _key_pem) = load_key(cert, key)?;
    #[cfg(any(target_os = "linux", target_os = "macos", windows))]
    let kit = (hosts.is_empty() && std::env::var_os("JPM_ACME_WEBROOT").is_none())
        .then(|| h3_kit::Identity::new(default.cert.clone(), _chain_pem, _key_pem));
    let default = Arc::new(default);
    let mut named = ResolvesServerCertUsingSni::new();
    let mut names = HashSet::new();
    let mut wildcards = Vec::new();
    for host in hosts {
        let name = crate::routing::validate_host_pattern(&host.host, "TLS host")?;
        if !names.insert(name.clone()) {
            return Err(io::Error::other(format!("duplicate TLS hostname: {name}")));
        }
        let (key, _, _) = load_key(&base.join(host.cert), &base.join(host.key))?;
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
        tcp: Arc::new(config),
        quic,
        #[cfg(any(target_os = "linux", target_os = "macos", windows))]
        kit,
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

pub async fn serve(
    address: &str,
    app: Router,
    live: crate::reload::Live,
    file_regions: bool,
) -> io::Result<()> {
    let tcp = TcpListener::bind(address).await?;
    let local = tcp.local_addr()?;
    let tcp = Tokio.tcp_listener(tcp.into_std()?)?;
    let tls = || {
        live.borrow()
            .tls
            .clone()
            .expect("TLS listener always has credentials")
    };
    let kernel = kernel_tls(file_regions).await;
    let kernel_retry_at = Arc::new(Mutex::new(None));
    let acceptors = |generation: &Credentials| {
        let user = TlsAcceptor::new(generation.tcp.clone());
        TcpAcceptors {
            kernel: kernel.map(|capabilities| user.clone().with_kernel_tls(capabilities)),
            user,
            kernel_retry_at: kernel_retry_at.clone(),
        }
    };
    let mut updates = live.clone();
    let mut generation = tls();
    let mut tcp_acceptor = acceptors(&generation);
    let h3 = H3Endpoint::bind(local, &generation)?;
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
    let mut tcp_workers = crate::plain::ConnectionWorkers::new(|(stream, peer, tls, app)| {
        tokio::task::spawn_local(serve_tcp(stream, peer, tls, app));
    })?;
    let h3 = h3.serve(app.clone(), live.clone());
    tokio::pin!(h3);
    eprintln!("Japka listening on https://{local} (HTTP/1.1, HTTP/2 and HTTP/3)");
    loop {
        tokio::select! {
            Ok(()) = updates.changed(), if cfg!(unix) => {
                let latest = tls();
                if !Arc::ptr_eq(&generation, &latest) {
                    tcp_acceptor = acceptors(&latest);
                    generation = latest;
                }
            }
            result = &mut h3 => return result,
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
                let latest = tls();
                if !Arc::ptr_eq(&generation, &latest) {
                    tcp_acceptor = acceptors(&latest);
                    generation = latest;
                }
                tcp_workers.dispatch((stream, peer, tcp_acceptor.clone(), app.clone()))?;
            }
        }
    }
}

enum H3Endpoint {
    #[cfg(any(target_os = "linux", target_os = "macos", windows))]
    Kit(Box<h3_kit::Endpoint>),
    Quinn(quinn::Endpoint),
}

impl H3Endpoint {
    fn bind(local: SocketAddr, generation: &Credentials) -> io::Result<Self> {
        #[cfg(any(target_os = "linux", target_os = "macos", windows))]
        match h3_kit::Endpoint::bind(local, generation) {
            Ok(Some(endpoint)) => return Ok(Self::Kit(Box::new(endpoint))),
            Ok(None) => {}
            Err(error) => eprintln!("Japka could not initialize quiche: {error}"),
        }
        quinn::Endpoint::server((*generation.quic).clone(), local).map(Self::Quinn)
    }

    async fn serve(self, app: Router, live: crate::reload::Live) -> io::Result<()> {
        match self {
            #[cfg(any(target_os = "linux", target_os = "macos", windows))]
            Self::Kit(endpoint) => endpoint.serve(app, live).await,
            Self::Quinn(endpoint) => serve_h3_quinn(endpoint, app, live).await,
        }
    }
}

async fn serve_h3_quinn(
    endpoint: quinn::Endpoint,
    app: Router,
    mut live: crate::reload::Live,
) -> io::Result<()> {
    let update_endpoint = |live: &crate::reload::Live| {
        if let Some(tls) = &live.borrow().tls {
            endpoint.set_server_config(Some((*tls.quic).clone()));
            #[cfg(any(target_os = "linux", target_os = "macos", windows))]
            if let Some(kit) = &tls.kit {
                kit.discard_pem();
            }
        }
    };
    update_endpoint(&live);
    eprintln!("Japka HTTP/3 backend: Quinn");
    loop {
        tokio::task::consume_budget().await;
        tokio::select! {
            // Quinn also consults this configuration when handling Initial packets.
            Ok(()) = live.changed(), if cfg!(unix) => update_endpoint(&live),
            incoming = endpoint.accept() => {
                let Some(incoming) = incoming else { return Err(io::Error::other("QUIC endpoint closed")); };
                let config = live.borrow().tls.as_ref().expect("TLS listener always has credentials").quic.clone();
                let Ok(connecting) = incoming.accept_with(config) else { continue };
                let app = app.clone();
                tokio::spawn(async move {
                    let Ok(conn) = connecting.await else {return};
                    if let Err(error) = serve_h3(conn, app).await { eprintln!("HTTP/3 connection: {error}"); }
                });
            }
        }
    }
}

async fn kernel_tls(file_regions: bool) -> Option<KernelTls> {
    if !file_regions || !cfg!(target_os = "linux") {
        return None;
    }
    tokio::task::spawn_blocking(|| {
        // The crate can hand TLS 1.3 to kernels that cannot replace RX keys.
        // Keep the record layer in rustls until both operations are supported.
        let release = std::fs::read_to_string("/proc/sys/kernel/osrelease").ok()?;
        let mut version = release.trim().split(['.', '-']);
        let major = version.next()?.parse::<u32>().ok()?;
        let minor = version.next()?.parse::<u32>().ok()?;
        if (major, minor) < (6, 13) {
            return None;
        }
        match KernelTls::probe() {
            Ok(kernel) => kernel.is_available().then_some(kernel),
            Err(error) => {
                eprintln!("HTTPS kernel TLS probe: {error}");
                None
            }
        }
    })
    .await
    .ok()
    .flatten()
}

async fn serve_tcp(
    stream: http_kit_io::tokio::TcpStream,
    peer: std::net::SocketAddr,
    tls: TcpAcceptors,
    app: Router,
) {
    if let Err(error) = stream.get_ref().set_nodelay(true) {
        eprintln!("TCP_NODELAY for {peer}: {error}");
    }
    let acceptor = tls
        .kernel
        .as_ref()
        .filter(|_| {
            tls.kernel_retry_at
                .lock()
                .unwrap()
                .is_none_or(|at| Instant::now() >= at)
        })
        .unwrap_or(&tls.user);
    let (stream, sni) = TCP_SNI
        .scope(RefCell::new(None), async {
            let stream = acceptor.accept(stream, &Tokio).await;
            (stream, NegotiatedSni(TCP_SNI.with(|slot| slot.take())))
        })
        .await;
    let stream = match stream {
        Ok(stream) => stream,
        Err(http_kit_tls::HandshakeError::Kernel(error)) => {
            // The probe tests TX key installation. RX installation can still
            // fail after the handoff consumed the userspace TLS connection.
            if matches!(
                error.kind(),
                io::ErrorKind::PermissionDenied
                    | io::ErrorKind::Unsupported
                    | io::ErrorKind::InvalidInput
            ) {
                *tls.kernel_retry_at.lock().unwrap() = Some(Instant::now() + KERNEL_RETRY_DELAY);
                eprintln!(
                    "HTTPS kernel TLS handshake from {peer}: {error}; retrying kernel TLS for new connections in {}s",
                    KERNEL_RETRY_DELAY.as_secs()
                );
            } else {
                eprintln!("HTTPS kernel TLS handshake from {peer}: {error}");
            }
            return;
        }
        Err(_) => return,
    };
    let result = if stream.alpn_protocol() == Some(b"h2") {
        let service = ServiceBuilder::new()
            .map_request(move |mut req: Request<_>| {
                let extensions = req.extensions_mut();
                extensions.insert(ConnectInfo(peer));
                extensions.insert(sni.clone());
                req
            })
            .map_response(normalize_headers)
            .service(app.into_service::<hyper::body::Incoming>());
        let io = TokioIo::new(CopyingPoll::new(stream).compat());
        h2_builder()
            .serve_connection(io, TowerToHyperService::new(service))
            .await
            .map_err(io::Error::other)
    } else {
        let file_regions = stream.mode() == Mode::Kernel;
        let (read, write) = stream.split();
        let config = http_kit_h1::ServerConfig::default();
        crate::plain::serve_http1(
            read,
            write,
            config,
            app,
            crate::plain::Https {
                peer,
                sni,
                file_regions,
            },
        )
        .await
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
pub(crate) fn normalize_headers(mut res: axum::response::Response) -> axum::response::Response {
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
    let (response, bodyless_status) = h3_response_head(response, is_head);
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

fn h3_response_head(
    response: axum::response::Response,
    is_head: bool,
) -> (axum::response::Response, bool) {
    let mut response = normalize_headers(response);
    if !response.headers().contains_key(axum::http::header::DATE) {
        let date = httpdate::fmt_http_date(std::time::SystemTime::now());
        response.headers_mut().insert(
            axum::http::header::DATE,
            date.parse().expect("valid HTTP date"),
        );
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
    (response, bodyless_status)
}
