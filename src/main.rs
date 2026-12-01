mod access_log;
mod config_review;
mod edge;
mod jpm;
mod migration;
mod plain;
#[cfg(windows)]
mod transmitfile;

mod policy;
mod proxy_hops;
mod reload;
mod routing;

mod settings;
mod sites;
mod static_io;
mod streams;

mod upstream;
mod websocket;
use axum::{
    Router,
    body::{Body, Bytes, HttpBody},
    extract::Request,
    http::{HeaderMap, StatusCode, Uri, header, uri::Authority},
    response::{IntoResponse, Response},
};
use hyper::body::{Frame, Incoming, SizeHint};
use hyper_util::{
    client::legacy::{Client, connect::HttpConnector},
    rt::TokioExecutor,
};
use std::{
    env, io,
    net::SocketAddr,
    path::PathBuf,
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    task::{Context, Poll},
    time::Duration,
};
use tokio::net::TcpListener;

#[derive(Clone, Copy)]
struct PeerAddr(SocketAddr);

fn error_page(code: StatusCode) -> Response {
    let number = code.as_u16();
    let reason = code.canonical_reason().unwrap_or("Request failed");
    let body = format!(
        r#"<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Japka | {number}</title></head>
<body><main><p>Japka</p><h1>{number} {reason}</h1></main></body>
</html>
"#
    );
    (code, [(header::CONTENT_TYPE, "text/html")], body).into_response()
}

struct Pool {
    client: upstream::Transport,
    failover: bool,
    preserve_host: bool,
    servers: Vec<upstream::Endpoint>,
    healthy: Vec<std::sync::atomic::AtomicBool>,
    next: AtomicUsize,
    active: Option<std::sync::Mutex<Vec<usize>>>,
    policy: policy::Policies,
}

fn is_protected_header(name: &header::HeaderName) -> bool {
    matches!(
        *name,
        header::CONTENT_LENGTH
            | header::HOST
            | header::CONTENT_TYPE
            | header::CONTENT_ENCODING
            | header::CONTENT_RANGE
            | header::AUTHORIZATION
            | header::COOKIE
            | header::SET_COOKIE
    )
}

fn is_hop_header(name: &header::HeaderName) -> bool {
    matches!(
        *name,
        header::CONNECTION
            | header::PROXY_AUTHENTICATE
            | header::PROXY_AUTHORIZATION
            | header::TE
            | header::TRAILER
            | header::TRANSFER_ENCODING
            | header::UPGRADE
    ) || matches!(name.as_str(), "keep-alive" | "proxy-connection")
}

fn connection_options(value: &header::HeaderValue) -> impl Iterator<Item = header::HeaderName> {
    value
        .as_bytes()
        .split(|&byte| byte == b',')
        .filter_map(|token| header::HeaderName::from_bytes(token.trim_ascii()).ok())
}

fn strip_response_trailers(trailers: &mut HeaderMap, connection_options: &[header::HeaderName]) {
    strip_hop_headers(trailers);
    for name in connection_options {
        trailers.remove(name);
    }
    let removed: Vec<_> = trailers
        .keys()
        .filter(|name| {
            is_protected_header(name)
                || matches!(
                    **name,
                    header::CACHE_CONTROL
                        | header::EXPECT
                        | header::MAX_FORWARDS
                        | header::PRAGMA
                        | header::RANGE
                        | header::WWW_AUTHENTICATE
                )
                || name.as_str().starts_with("if-")
        })
        .cloned()
        .collect();
    for name in removed {
        trailers.remove(name);
    }
}

fn strip_hop_headers(headers: &mut HeaderMap) -> bool {
    strip_hop_headers_with(headers, |_| {})
}

// Return true when stripping hides metadata from the shared cache's eligibility checks.
fn strip_hop_headers_with(
    headers: &mut HeaderMap,
    mut record: impl FnMut(&header::HeaderName),
) -> bool {
    // Most messages carry no hop-by-hop fields. One scan avoids a hash lookup per name.
    if !headers.keys().any(is_hop_header) {
        return false;
    }
    let mut bypass_cache = headers.contains_key(header::TRAILER);
    if let header::Entry::Occupied(connection) = headers.entry(header::CONNECTION) {
        let (_, mut values) = connection.remove_entry_mult();
        let first = values.next().unwrap();
        let remaining: Vec<_> = values.collect();
        for value in std::iter::once(first).chain(remaining) {
            for name in connection_options(&value) {
                if !is_protected_header(&name) {
                    record(&name);
                    if headers.remove(&name).is_some() && !is_hop_header(&name) {
                        bypass_cache = true;
                    }
                }
            }
        }
    }
    for name in [
        header::HeaderName::from_static("keep-alive"),
        header::HeaderName::from_static("proxy-connection"),
        header::PROXY_AUTHENTICATE,
        header::PROXY_AUTHORIZATION,
        header::TE,
        header::TRAILER,
        header::TRANSFER_ENCODING,
        header::UPGRADE,
    ] {
        headers.remove(name);
    }
    bypass_cache
}

struct Lease(Arc<Pool>, usize);
impl Drop for Lease {
    fn drop(&mut self) {
        if let Some(active) = &self.0.active {
            active.lock().unwrap_or_else(|e| e.into_inner())[self.1] -= 1;
        }
    }
}

struct ProxyBody {
    inner: Incoming,
    connection_options: Vec<header::HeaderName>,
    _lease: Option<Lease>,
}

impl HttpBody for ProxyBody {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Self::Data>, Self::Error>>> {
        let this = self.get_mut();
        let mut polled = Pin::new(&mut this.inner).poll_frame(cx);
        if let Poll::Ready(Some(Ok(frame))) = &mut polled
            && let Some(trailers) = frame.trailers_mut()
        {
            strip_response_trailers(trailers, &this.connection_options);
        }
        polled
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

async fn proxy(pool: Arc<Pool>, mut req: Request, authority: Option<Authority>) -> Response {
    let upgrade = websocket::requests_upgrade(req.headers());
    if upgrade
        && (req.method() != axum::http::Method::GET
            || req.version() != axum::http::Version::HTTP_11
            || !websocket::connection_upgrade(req.headers())
            || !axum::body::HttpBody::is_end_stream(req.body())
            || req.extensions().get::<websocket::KitUpgrade>().is_none())
    {
        return error_page(StatusCode::BAD_REQUEST);
    }
    if let Err(status) = proxy_hops::check_via(req.headers()) {
        return error_page(status);
    }
    let max_forwards = match proxy_hops::next_max_forwards(req.method(), req.headers()) {
        Ok(value) => value,
        Err(StatusCode::NO_CONTENT) => return StatusCode::NO_CONTENT.into_response(),
        Err(status) => return error_page(status),
    };
    let client_version = req.version();
    *req.version_mut() = axum::http::Version::HTTP_11;
    let bypass_cache = strip_hop_headers(req.headers_mut());
    let handshake = if upgrade {
        let Some(handshake) = websocket::Handshake::new(req.headers()) else {
            return error_page(StatusCode::BAD_REQUEST);
        };
        websocket::set_upgrade_headers(req.headers_mut());
        Some(handshake)
    } else {
        None
    };
    let cache_key = if handshake.is_some() || bypass_cache {
        None
    } else {
        match pool.policy.cache_lookup(&req) {
            policy::Lookup::Hit(response) => return response,
            policy::Lookup::Miss(key) => key,
            policy::Lookup::Wait(waiter) => {
                if let Some(response) = waiter.cached_response().await {
                    return response;
                }
                None
            }
        }
    };
    let Some((mut index, mut lease)) = pool.select(None) else {
        return error_page(StatusCode::SERVICE_UNAVAILABLE);
    };
    proxy_hops::append_via(req.headers_mut(), client_version);
    if let Some(value) = max_forwards {
        req.headers_mut().insert(header::MAX_FORWARDS, value);
    }
    let logging = req.extensions().get::<access_log::Enabled>().is_some();
    let replayable = pool.failover
        && pool.servers.len() > 1
        && handshake.is_none()
        && matches!(
            *req.method(),
            axum::http::Method::GET | axum::http::Method::HEAD
        )
        && axum::body::HttpBody::is_end_stream(req.body());
    let (parts, body) = req.into_parts();
    let mut retry = replayable.then(|| Request::from_parts(parts.clone(), Body::empty()));
    let mut req = Request::from_parts(parts, body);
    let deadline = tokio::time::Instant::now() + Duration::from_secs(60);
    let preserved_host = authority.filter(|_| pool.preserve_host);
    let result = loop {
        let result = pool
            .client
            .send(&pool.servers[index], req, preserved_host.as_ref(), deadline)
            .await;
        if matches!(&result, Err(upstream::RequestError::Connect(_)))
            && let Some(next_request) = retry.take()
            && let Some((next_index, next_lease)) = pool.select(Some(index))
        {
            index = next_index;
            lease = next_lease;
            req = next_request;
            continue;
        }
        break result;
    };
    let mut response = match result {
        Ok(response) if response.status() == StatusCode::SWITCHING_PROTOCOLS => {
            websocket::switch_protocols(response, handshake, lease)
        }
        Ok(mut response) => {
            // Upstreams use HTTP/1.1. Only a chunked response can carry trailers.
            let may_have_trailers = response.body().size_hint().exact().is_none();
            let mut connection_options = Vec::new();
            let bypass_cache = strip_hop_headers_with(response.headers_mut(), |name| {
                if may_have_trailers {
                    connection_options.push(name.clone());
                }
            });
            if matches!(
                response.status(),
                StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED
            ) {
                response.headers_mut().remove(header::CONTENT_LENGTH);
            }
            let response = if may_have_trailers || lease.is_some() {
                response.map(|body| {
                    Body::new(ProxyBody {
                        inner: body,
                        connection_options,
                        _lease: lease,
                    })
                })
            } else {
                response.map(Body::new)
            };
            let cache_key = cache_key.filter(|_| !bypass_cache);
            pool.policy.cache_response(cache_key, response).await
        }
        Err(upstream::RequestError::InvalidUri) => return error_page(StatusCode::BAD_REQUEST),
        Err(upstream::RequestError::Connect(error) | upstream::RequestError::Exchange(error)) => {
            let mut response = error_page(StatusCode::BAD_GATEWAY);
            if logging && let Some(reason) = upstream::tls_diagnostic(&error) {
                response
                    .extensions_mut()
                    .insert(access_log::UpstreamTlsError(reason));
            }
            response
        }
        Err(upstream::RequestError::Timeout) => error_page(StatusCode::GATEWAY_TIMEOUT),
    };
    if logging {
        response
            .extensions_mut()
            .insert(pool.servers[index].authority.clone());
    }
    response
}

fn print_help() {
    println!(
        "japka {} - HTTP reverse proxy, load balancer and static file server

Usage:
  japka                         Start the server using environment/JAPKA_CONFIG
  japka config test             Validate configuration and exit 0 (valid) or 1 (invalid)
  japka config list [--json]    List startup settings and the reloadable file schema
  japka config schema           Print the JSON Schema for JAPKA_CONFIG
  japka config show [--json]    Show resolved routes, sites and TLS file references
  japka config plan BASE CANDIDATE [--json]
                                Validate both files in this environment and preview changes
  japka migrate nginx [DUMP|-]  Translate an `nginx -T` dump into a candidate report (exit 0/2/1)
  japka --version | -V          Print version information
  japka --help | -h             Show this help message

Key environment variables:
  LISTEN                HTTP bind address (default: 127.0.0.1:$PORT or 127.0.0.1:8080)
  DOCUMENT_ROOT         Default static site directory (default: public)
  JAPKA_CONFIG           Path to reloadable JSON configuration (sites, routes, tls, proxy)
  TLS_LISTEN             HTTPS bind address with HTTP/3 when available (requires TLS credentials)
  UPSTREAMS             Comma-separated default /api/ upstream endpoints
  JAPKA_ACCESS_LOG       Set to 1 for JSON access records on stderr",
        env!("CARGO_PKG_VERSION")
    );
}

fn main() {
    let args: Vec<_> = env::args().skip(1).collect();
    let result = match args
        .iter()
        .map(String::as_str)
        .collect::<Vec<_>>()
        .as_slice()
    {
        [] => runtime(Mode::Serve),
        ["config", "test"] => migration::validation(runtime(Mode::Test)),
        ["config", "list"] | ["config", "list", "--json"] => config_review::list(),
        ["config", "schema"] => config_review::schema(),
        ["config", "show"] | ["config", "show", "--json"] => config_review::show(),
        ["config", "plan", base, candidate] | ["config", "plan", base, candidate, "--json"] => {
            config_review::plan(base, candidate)
        }
        ["migrate", "nginx"] => migration::run("-"),
        ["migrate", "nginx", "--help"]
        | ["migrate", "nginx", "-h"]
        | ["migrate", "--help"]
        | ["migrate", "-h"]
        | ["config", "--help"]
        | ["config", "-h"]
        | [
            "config",
            "test" | "list" | "show" | "plan" | "schema",
            "--help" | "-h",
        ]
        | ["--help"]
        | ["-h"] => {
            print_help();
            Ok(())
        }
        ["--version"] | ["-V"] => {
            println!("japka {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        ["migrate", "nginx", path] => migration::run(path),
        _ => migration::usage(),
    };
    if let Err(error) = result {
        eprintln!("Japka error: {error}");
        std::process::exit(1);
    }
}

// Linux can give a process two CPUs of time while allowing it to run on many
// more CPUs. A pinned pair and a quota-limited pod measured differently.
fn wider_cpu_affinity(cpus: usize) -> bool {
    let Ok(status) = std::fs::read_to_string("/proc/thread-self/status") else {
        return false;
    };
    let Some(mask) = status
        .lines()
        .find_map(|line| line.strip_prefix("Cpus_allowed:"))
    else {
        return false;
    };
    let count = mask.trim().split(',').try_fold(0usize, |sum, word| {
        u32::from_str_radix(word, 16).map(|bits| sum + bits.count_ones() as usize)
    });
    count.is_ok_and(|count| count > cpus)
}

enum Mode<'a> {
    Serve,
    Test,
    Inspect {
        path: Option<&'a std::path::Path>,
        snapshot: &'a mut config_review::Snapshot,
    },
}

impl<'a> Mode<'a> {
    fn check(&self) -> bool {
        !matches!(self, Self::Serve)
    }
    fn path(&self) -> Option<PathBuf> {
        match self {
            Self::Inspect {
                path: Some(path), ..
            } => Some(path.to_path_buf()),
            _ => env::var_os("JAPKA_CONFIG").map(PathBuf::from),
        }
    }
    fn snapshot(self) -> Option<&'a mut config_review::Snapshot> {
        match self {
            Self::Inspect { snapshot, .. } => Some(snapshot),
            _ => None,
        }
    }
}

fn runtime(mode: Mode<'_>) -> io::Result<()> {
    let check = mode.check();
    let cpus = std::thread::available_parallelism().map_or(1, |count| count.get());
    let enable_sendfile = match env::var("JAPKA_SENDFILE").as_deref() {
        Ok("0") => false,
        Ok("1") => true,
        Err(env::VarError::NotPresent) => cfg!(any(windows, target_os = "linux")),
        _ => return Err(io::Error::other("JAPKA_SENDFILE must be 0 or 1")),
    };
    let streams = streams::configured()?;
    let direct_http = cfg!(target_os = "linux")
        && enable_sendfile
        && streams.is_empty()
        && env::var_os("TLS_LISTEN").is_none()
        && env::var_os("JAPKA_STATIC_LISTEN").is_none()
        && !policy::compression_from_env()?;
    let workers = match env::var("TOKIO_WORKER_THREADS") {
        Ok(value) => value
            .parse::<std::num::NonZeroUsize>()
            .map_err(|_| io::Error::other("TOKIO_WORKER_THREADS must be a positive integer"))?
            .get(),
        Err(env::VarError::NotPresent) if direct_http && cpus == 2 && wider_cpu_affinity(cpus) => 1,
        Err(env::VarError::NotPresent) => cpus,
        Err(error) => return Err(io::Error::other(error)),
    };
    // A larger proxy, including a file-configured server that can gain routes
    // on reload, uses the shared scheduler.
    let independent_io = direct_http
        && workers > 1
        && (workers == 2 || (mode.path().is_none() && routing::from_env()?.is_empty()));
    let blocking_threads = match env::var("JAPKA_BLOCKING_THREADS") {
        Ok(value) => usize::from(
            value
                .parse::<std::num::NonZeroU16>()
                .map_err(|_| {
                    io::Error::other("JAPKA_BLOCKING_THREADS must be between 1 and 65535")
                })?
                .get(),
        ),
        Err(env::VarError::NotPresent) if direct_http && workers == 1 && cpus == 2 => 2,
        Err(env::VarError::NotPresent) if independent_io && workers <= cpus && workers <= 4 => {
            workers
        }
        Err(env::VarError::NotPresent) => 1,
        Err(error) => return Err(io::Error::other(error)),
    };
    if !check {
        eprintln!("Japka workers: {workers} network, up to {blocking_threads} blocking");
    }
    if independent_io && blocking_threads >= workers {
        let reactors = plain::WorkerReactors::new(workers, blocking_threads);
        return reactors
            .runtime(0)?
            .block_on(run(mode, Some(reactors), enable_sendfile, streams));
    }
    let mut runtime = if workers == 1 {
        tokio::runtime::Builder::new_current_thread()
    } else {
        let mut runtime = tokio::runtime::Builder::new_multi_thread();
        runtime.worker_threads(workers);
        runtime
    };
    runtime
        .enable_all()
        .max_blocking_threads(blocking_threads)
        .build()?
        .block_on(tokio::task::LocalSet::new().run_until(run(mode, None, enable_sendfile, streams)))
}

enum Target {
    Proxy(Arc<Pool>),
    Static(sites::Site),
}

async fn shutdown_signal() {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{SignalKind, signal};
        let mut term = signal(SignalKind::terminate()).ok();
        let mut int = signal(SignalKind::interrupt()).ok();
        tokio::select! {
            _ = async {
                if let Some(ref mut s) = term {
                    s.recv().await;
                } else {
                    std::future::pending::<()>().await;
                }
            } => {}
            _ = async {
                if let Some(ref mut s) = int {
                    s.recv().await;
                } else {
                    std::future::pending::<()>().await;
                }
            } => {}
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}

fn env_utf8(name: &str) -> io::Result<Option<String>> {
    match env::var(name) {
        Ok(value) => Ok(Some(value)),
        Err(env::VarError::NotPresent) => Ok(None),
        Err(_) => Err(io::Error::other(format!("{name} must be valid UTF-8"))),
    }
}

struct Dispatch {
    live: reload::Live,
    default_site: sites::Site,
    stream_chunk: usize,
    acme_root: Option<Arc<jpm::AcmeRoot>>,
}

impl Dispatch {
    // Select from one generation before yielding. In-flight requests retain their own target.
    fn handle(&self, req: Request) -> impl Future<Output = Response> + Send + use<> {
        let host_check = routing::validate_host(&req);
        let generation = self.live.borrow();
        let authority = host_check.as_ref().ok().and_then(Option::as_ref);
        let host =
            authority.map(|authority| routing::hostname_key(authority.host()).to_ascii_lowercase());
        let host_policy = host
            .as_deref()
            .and_then(|name| {
                generation
                    .jpm_hosts
                    .iter()
                    .find(|policy| routing::host_matches(&policy.host, name))
            })
            .cloned();
        let secure = req.extensions().get::<policy::SecureTransport>().is_some();
        let managed = self.acme_root.is_some();
        let sni_mismatch = secure
            && if let Some(name) = host.as_deref() {
                let has_cert = generation
                    .tls
                    .as_ref()
                    .is_some_and(|tls| tls.has_host(name));
                let sni = req
                    .extensions()
                    .get::<edge::NegotiatedSni>()
                    .and_then(|sni| sni.0.as_deref());
                if managed {
                    !has_cert
                        || sni != Some(name)
                        || !host_policy.as_ref().is_some_and(|policy| policy.tls)
                } else {
                    has_cert && sni != Some(name)
                }
            } else {
                managed
            };
        let acme_root = self.acme_root.clone();
        let target =
            routing::pick(&generation.routes, req.uri().path(), host.as_deref()).map(|pool| {
                if let Some(pool) = pool {
                    Target::Proxy(pool)
                } else {
                    let matched = host
                        .as_deref()
                        .and_then(|host| generation.sites.iter().find(|(name, _)| host == name));
                    Target::Static(matched.map_or(&self.default_site, |(_, site)| site).clone())
                }
            });
        let stream_chunk = self.stream_chunk;
        async move {
            let authority = match host_check {
                Ok(authority) => authority,
                Err(status) => return error_page(status),
            };
            if !secure
                && let Some(root) = acme_root
                && let Some(response) = jpm::acme(root, req.method(), req.uri().path()).await
            {
                response
            } else if sni_mismatch {
                error_page(StatusCode::MISDIRECTED_REQUEST)
            } else if static_io::has_repeated_condition(req.headers()) {
                error_page(StatusCode::BAD_REQUEST)
            } else {
                let early = host_policy
                    .as_ref()
                    .and_then(|policy| policy.respond(secure, host.as_deref(), &req));
                let mut response = if let Some(response) = early {
                    response
                } else {
                    match target {
                        Err(status) => error_page(status),
                        Ok(Target::Proxy(_))
                            if req
                                .extensions()
                                .get::<plain::Transport>()
                                .is_some_and(|mode| mode.static_only) =>
                        {
                            error_page(StatusCode::NOT_FOUND)
                        }
                        Ok(Target::Proxy(pool)) => {
                            let mut req = req;
                            let activity = req
                                .extensions_mut()
                                .remove::<Arc<plain::peer::Activity>>()
                                .filter(|_| !websocket::requests_upgrade(req.headers()));
                            let response = proxy(pool, req, authority);
                            if let Some(activity) = activity {
                                activity.respond(response).await
                            } else {
                                response.await
                            }
                        }
                        Ok(Target::Static(site)) => {
                            static_io::serve_static(
                                site.root,
                                site.files,
                                stream_chunk,
                                site.cache,
                                req,
                            )
                            .await
                        }
                    }
                };
                if secure && let Some(policy) = &host_policy {
                    policy.set_hsts(&mut response);
                }
                response
            }
        }
    }
}

#[derive(Clone)]
struct PlainApp {
    router: Router,
    direct: Option<Arc<Dispatch>>,
}

impl PlainApp {
    // Installing any middleware disables direct dispatch by construction.
    fn with_middleware(self, apply: impl FnOnce(Router) -> Router) -> Self {
        Self {
            router: apply(self.router),
            direct: None,
        }
    }

    async fn respond(&self, req: Request) -> Response {
        // Keep Axum's method-specific HEAD and CONNECT response handling.
        if req.method() == axum::http::Method::GET
            && let Some(dispatch) = &self.direct
        {
            return dispatch.handle(req).await;
        }
        tower::ServiceExt::oneshot(self.router.clone(), req)
            .await
            .unwrap()
    }
}

async fn run(
    mode: Mode<'_>,
    reactors: Option<plain::WorkerReactors>,
    enable_sendfile: bool,
    streams: Vec<streams::ListenerConfig>,
) -> io::Result<()> {
    let check = mode.check();
    let stream_chunk = static_io::stream_chunk_bytes()?;
    let root = PathBuf::from(env::var_os("DOCUMENT_ROOT").unwrap_or_else(|| "public".into()));
    let default_site = sites::Site::open(&root, stream_chunk)?;
    let (live, tls_address) = reload::start(stream_chunk, mode)?;
    let dispatch = Arc::new(Dispatch {
        live: live.clone(),
        default_site,
        stream_chunk,
        acme_root: env::var_os("JPM_ACME_WEBROOT")
            .map(|path| Arc::new(jpm::AcmeRoot::new(path.into()))),
    });
    let fallback = dispatch.clone();
    let app = Router::new().fallback_service(tower::service_fn(move |req| {
        let future = fallback.handle(req);
        async move { Ok::<_, std::convert::Infallible>(future.await) }
    }));
    let app = PlainApp {
        router: app,
        direct: Some(dispatch),
    };
    let initial_policies = live.borrow().policies.clone();
    let app = initial_policies.apply_inner(app, live.clone());
    let app = edge::redirect_from_env(app)?;
    let app = initial_policies.apply_access(app);
    let app = access_log::configure(app)?;
    let compression = initial_policies.compression_enabled();
    let address = match env_utf8("LISTEN")? {
        Some(value) => value,
        None => {
            let port = env_utf8("PORT")?.unwrap_or_else(|| "8080".into());
            format!("127.0.0.1:{port}")
        }
    };
    let static_addr = env_utf8("JAPKA_STATIC_LISTEN")?;
    if check {
        let mut resolved_tcp = std::collections::HashSet::new();
        for (name, addr) in std::iter::once(("LISTEN", &address))
            .chain(tls_address.as_ref().map(|a| ("TLS_LISTEN", a)))
            .chain(static_addr.as_ref().map(|a| ("JAPKA_STATIC_LISTEN", a)))
        {
            let addrs: std::collections::HashSet<_> = tokio::net::lookup_host(addr)
                .await
                .map_err(|e| io::Error::other(format!("{name} ({addr}): {e}")))?
                .collect();
            if addrs.is_empty() {
                return Err(io::Error::other(format!(
                    "{name} ({addr}) did not resolve to any socket address"
                )));
            }
            for sock in addrs {
                if sock.port() != 0 && !resolved_tcp.insert(sock) {
                    return Err(io::Error::other(format!(
                        "conflicting listener address {sock} on {name}"
                    )));
                }
            }
        }
        for stream in &streams {
            if stream.tcp && stream.address.port() != 0 && !resolved_tcp.insert(stream.address) {
                return Err(io::Error::other(format!(
                    "conflicting TCP listener address {}",
                    stream.address
                )));
            }
        }
        return Ok(());
    }
    let listener = TcpListener::bind(&address)
        .await
        .map_err(|e| io::Error::new(e.kind(), format!("bind LISTEN ({address}): {e}")))?;
    eprintln!("Japka listening on http://{}", listener.local_addr()?);
    let mut jobs = tokio::task::JoinSet::new();
    for service in streams::bind(streams).await? {
        let task = service.spawn();
        jobs.spawn(async move { task.await.map_err(io::Error::other)? });
    }
    if let Some(address) = tls_address {
        let secure = app.router.clone();
        jobs.spawn_local(async move {
            edge::serve(&address, secure, live, enable_sendfile && !compression).await
        });
    }
    if let Some(addr) = static_addr {
        let static_listener = TcpListener::bind(&addr).await.map_err(|e| {
            io::Error::new(e.kind(), format!("bind JAPKA_STATIC_LISTEN ({addr}): {e}"))
        })?;
        eprintln!(
            "Japka static listener on http://{}",
            static_listener.local_addr()?
        );
        jobs.spawn_local(plain::serve(
            static_listener,
            app.clone(),
            plain::Transport {
                regions: enable_sendfile && !compression,
                static_only: true,
            },
        ));
    }
    let transport = plain::Transport {
        regions: enable_sendfile && !compression,
        static_only: false,
    };
    if let Some(reactors) = reactors {
        let outcome = tokio::select! {
            result = reactors.serve(listener, app, transport) => result,
            _ = shutdown_signal() => Ok(()),
        };
        access_log::flush();
        return outcome;
    }
    jobs.spawn_local(plain::serve(listener, app, transport));
    let outcome = tokio::select! {
        result = jobs.join_next() => {
            result
                .ok_or_else(|| io::Error::other("no listeners"))?
                .map_err(io::Error::other)?
        }
        _ = shutdown_signal() => {
            jobs.abort_all();
            Ok(())
        }
    };
    access_log::flush();
    outcome
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strip_hop_headers_protects_framing_and_handles_non_utf8_connection() {
        let mut headers = HeaderMap::new();
        headers.insert(
            header::CONNECTION,
            header::HeaderValue::from_bytes(b"content-length, x-hop, \x80, authorization, x-hop-2")
                .unwrap(),
        );
        headers.insert(
            header::CONTENT_LENGTH,
            header::HeaderValue::from_static("5"),
        );
        headers.insert(
            header::AUTHORIZATION,
            header::HeaderValue::from_static("Bearer tok"),
        );
        headers.insert("x-hop", header::HeaderValue::from_static("1"));
        headers.insert("x-hop-2", header::HeaderValue::from_static("2"));
        headers.insert(
            header::TRANSFER_ENCODING,
            header::HeaderValue::from_static("chunked"),
        );

        strip_hop_headers(&mut headers);
        assert_eq!(headers.get(header::CONTENT_LENGTH).unwrap(), "5");
        assert_eq!(headers.get(header::AUTHORIZATION).unwrap(), "Bearer tok");
        assert!(!headers.contains_key(header::CONNECTION));
        assert!(!headers.contains_key(header::TRANSFER_ENCODING));
        assert!(!headers.contains_key("x-hop"));
        assert!(!headers.contains_key("x-hop-2"));

        let mut headers = HeaderMap::new();
        headers.insert("keep-alive", header::HeaderValue::from_static("timeout=5"));
        headers.insert(header::TE, header::HeaderValue::from_static("trailers"));
        headers.insert(header::ETAG, header::HeaderValue::from_static("\"v1\""));
        strip_hop_headers(&mut headers);
        assert!(!headers.contains_key("keep-alive"));
        assert!(!headers.contains_key(header::TE));
        assert_eq!(headers.get(header::ETAG).unwrap(), "\"v1\"");
    }

    #[test]
    fn response_trailers_preserve_end_to_end_metadata() {
        let mut headers = HeaderMap::new();
        headers.insert(header::CONNECTION, "X-Origin-Debug".parse().unwrap());
        let mut options = Vec::new();
        strip_hop_headers_with(&mut headers, |name| options.push(name.clone()));

        let mut trailers = HeaderMap::new();
        trailers.insert("x-origin-debug", "complete".parse().unwrap());
        trailers.insert(header::WWW_AUTHENTICATE, "Basic".parse().unwrap());
        trailers.insert(header::CACHE_CONTROL, "public".parse().unwrap());
        trailers.insert(header::CONTENT_LENGTH, "12".parse().unwrap());
        trailers.append("x-checksum", "first".parse().unwrap());
        trailers.append("x-checksum", "second".parse().unwrap());
        strip_response_trailers(&mut trailers, &options);

        let values: Vec<_> = trailers.get_all("x-checksum").iter().collect();
        assert_eq!(trailers.len(), 2);
        assert_eq!(values, ["first", "second"]);
    }
}
