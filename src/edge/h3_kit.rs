use super::{CertificateDer, NegotiatedSni, normalize_headers};
use crate::reload::Live;
use axum::{
    Router,
    body::{Body, HttpBody},
    http::{
        Method, StatusCode,
        header::{CONTENT_LENGTH, DATE},
    },
};
use http_kit_h3::{ConnectionInfo, Server, ServerConfig};
use http_kit_io::{FromStd, tokio::Tokio};
use std::{
    future::pending,
    io, net,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime},
};
use tokio::sync::{oneshot, watch};
use tower::ServiceExt;

const MAX_H3_HEADER_BYTES: u64 = 64 * 1024;
const ROTATION_DRAIN_TIMEOUT: Duration = Duration::from_secs(5);
type Chain = Arc<[CertificateDer<'static>]>;

pub(super) struct Identity {
    chain: Chain,
    // The endpoint consumes the PEM after selecting this generation.
    pem: Mutex<Option<http_kit_h3::Identity>>,
}

impl Identity {
    pub(super) fn new(chain: Vec<CertificateDer<'static>>, cert: Vec<u8>, key: Vec<u8>) -> Self {
        Self {
            chain: chain.into(),
            pem: Mutex::new(Some(http_kit_h3::Identity::from_pem(cert, key))),
        }
    }
}

pub(super) struct Endpoint {
    local: net::SocketAddr,
    active: watch::Sender<Option<Chain>>,
}

impl Endpoint {
    pub(super) fn new(
        local: net::SocketAddr,
        live: Live,
    ) -> (Self, impl Fn() -> bool + Clone + Send + Sync) {
        let (active, advertised) = watch::channel::<Option<Chain>>(None);
        let advertises = move || {
            let advertised = advertised.borrow();
            let generation = live.borrow();
            let selected = generation.tls.as_deref().and_then(|tls| tls.kit.as_ref());
            // TCP connections outlive credential changes. Compare at response
            // time, including when the supervisor has yet to process a reload.
            matches!((&*advertised, selected), (Some(active), Some(identity)) if *active == identity.chain)
        };
        (Self { local, active }, advertises)
    }

    pub(super) async fn serve(self, app: Router, mut live: Live) {
        let mut socket = None;
        loop {
            let generation = live.borrow_and_update().tls.clone();
            let Some(identity) = generation.as_deref().and_then(|tls| tls.kit.as_ref()) else {
                socket = None;
                next_reload(&mut live).await;
                continue;
            };
            let chain = identity.chain.clone();
            let bound = match socket.take() {
                Some(socket) => Ok(socket),
                None => net::UdpSocket::bind(self.local),
            };
            let server =
                bound.and_then(|bound| {
                    let pem =
                        identity.pem.lock().unwrap().take().ok_or_else(|| {
                            io::Error::other("missing HTTP/3 certificate material")
                        })?;
                    let udp = Tokio.udp_socket(bound.try_clone()?)?;
                    let config = ServerConfig::new(pem, MAX_H3_HEADER_BYTES);
                    let server = Server::new(udp, Tokio, &config).map_err(io::Error::other)?;
                    socket = Some(bound);
                    Ok(server)
                });
            let server = match server {
                Ok(server) => server,
                Err(error) => {
                    eprintln!("Japka could not initialize quiche: {error}");
                    next_reload(&mut live).await;
                    continue;
                }
            };
            drop(generation);

            let requests = live.clone();
            let service = |request| request_on_fixed_identity(request, app.clone(), &requests);
            let (drain, shutdown) = oneshot::channel();
            let serve = server.serve_until(&service, async {
                let _ = shutdown.await;
            });
            tokio::pin!(serve);
            self.active.send_replace(Some(chain.clone()));
            eprintln!("Japka HTTP/3 backend: quiche");
            let changed = tokio::select! {
                biased;
                () = identity_changed(&mut live, &chain) => true,
                result = &mut serve => {
                    if let Err(error) = result {
                        eprintln!("Japka HTTP/3 listener: {error}");
                    }
                    false
                }
            };
            self.active.send_replace(None);

            if changed {
                eprintln!("Japka HTTP/3 identity changed; draining quiche");
                let _ = drain.send(());
                if let Ok(Err(error)) =
                    tokio::time::timeout(ROTATION_DRAIN_TIMEOUT, &mut serve).await
                {
                    eprintln!("Japka HTTP/3 drain: {error}");
                }
                // The driver and its duplicate socket drop before starting
                // another driver or releasing the bound socket in TCP-only mode.
            } else {
                socket = None;
                next_reload(&mut live).await;
            }
        }
    }
}

async fn identity_changed(live: &mut Live, chain: &Chain) {
    loop {
        {
            let generation = live.borrow_and_update();
            match generation.tls.as_deref().and_then(|tls| tls.kit.as_ref()) {
                Some(current) if current.chain == *chain => {
                    current.pem.lock().unwrap().take();
                }
                _ => return,
            }
        }
        next_reload(live).await;
    }
}

async fn next_reload(live: &mut Live) {
    if live.changed().await.is_err() {
        // The sender is dropped on platforms without live reload.
        pending::<()>().await;
    }
}

async fn request_on_fixed_identity(
    request: http_kit::Request,
    app: Router,
    live: &Live,
) -> http_kit::Response {
    // HTTP Kit 0.6.2 exposes peer addresses, but does not report TLS SNI.
    // Requests on a retiring endpoint must never serve a named identity.
    if live
        .borrow()
        .tls
        .as_deref()
        .and_then(|tls| tls.kit.as_ref())
        .is_none()
    {
        return crate::plain::kit_response(crate::error_page(StatusCode::MISDIRECTED_REQUEST));
    }
    let (mut parts, body) = request.into_parts();
    let peer = parts
        .extensions
        .get::<ConnectionInfo>()
        .expect("the HTTP/3 server attaches connection information")
        .peer_addr();
    parts.extensions.insert(crate::PeerAddr(peer));
    parts.extensions.insert(NegotiatedSni(None));
    let is_head = parts.method == Method::HEAD;
    let request = axum::extract::Request::from_parts(parts, Body::new(body));
    let mut response = normalize_headers(app.oneshot(request).await.unwrap());
    if !response.headers().contains_key(DATE) {
        let date = httpdate::fmt_http_date(SystemTime::now());
        response
            .headers_mut()
            .insert(DATE, date.parse().expect("valid HTTP date"));
    }
    let status = response.status();
    if status.is_informational()
        || matches!(status, StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED)
    {
        *response.body_mut() = Body::empty();
    } else if is_head
        && !response.headers().contains_key(CONTENT_LENGTH)
        && let Some(length) = response.body().size_hint().exact()
    {
        response.headers_mut().insert(CONTENT_LENGTH, length.into());
    }
    crate::plain::kit_response(response)
}
