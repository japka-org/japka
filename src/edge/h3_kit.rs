use super::{
    CertificateDer, Credentials, MAX_H3_HEADER_BYTES, NegotiatedSni, h3_response_head,
    serve_h3_quinn,
};
use axum::{Router, body::Body, extract::ConnectInfo, http::Method};
use http_kit_h3::{ConnectionInfo, Server, ServerConfig};
use http_kit_io::{
    FromStd,
    tokio::{Tokio, UdpSocket},
};
use std::{
    future::pending,
    io, net,
    sync::{Arc, Mutex},
    time::Duration,
};
use tower::ServiceExt;

const ROTATION_DRAIN_TIMEOUT: Duration = Duration::from_secs(5);

pub(super) struct Identity {
    chain: Arc<[CertificateDer<'static>]>,
    // Consume the encoded key when the generation is selected for serving.
    pem: Mutex<Option<http_kit_h3::Identity>>,
}

impl Identity {
    pub(super) fn new(chain: Vec<CertificateDer<'static>>, cert: Vec<u8>, key: Vec<u8>) -> Self {
        Self {
            chain: chain.into(),
            pem: Mutex::new(Some(http_kit_h3::Identity::from_pem(cert, key))),
        }
    }

    pub(super) fn discard_pem(&self) {
        self.pem.lock().unwrap().take();
    }
}

pub(super) struct Endpoint {
    socket: net::UdpSocket,
    active: Active,
}

struct Active {
    server: Server<UdpSocket, Tokio>,
    chain: Arc<[CertificateDer<'static>]>,
}

impl Active {
    fn new(socket: &net::UdpSocket, identity: &Identity) -> io::Result<Self> {
        let pem = identity
            .pem
            .lock()
            .unwrap()
            .take()
            .ok_or_else(|| io::Error::other("missing HTTP/3 certificate material"))?;
        let config = ServerConfig::new(pem, MAX_H3_HEADER_BYTES);
        let quiche_socket = Tokio.udp_socket(socket.try_clone()?)?;
        let server = Server::new(quiche_socket, Tokio, &config).map_err(io::Error::other)?;
        Ok(Self {
            server,
            chain: identity.chain.clone(),
        })
    }

    async fn serve_until_rotation(
        self,
        app: &Router,
        live: &mut crate::reload::Live,
    ) -> io::Result<()> {
        eprintln!("Japka HTTP/3 backend: quiche");
        let service = |request| request_on_fixed_identity(request, app.clone());
        let (drain, shutdown) = tokio::sync::oneshot::channel();
        let serve = self.server.serve_until(&service, async {
            let _ = shutdown.await;
        });
        tokio::pin!(serve);
        tokio::select! {
            biased;
            () = identity_changed(live, &self.chain) => {}
            result = &mut serve => return result.map_err(io::Error::other),
        }
        eprintln!("Japka HTTP/3 certificate changed; draining quiche");
        let _ = drain.send(());
        if let Ok(result) = tokio::time::timeout(ROTATION_DRAIN_TIMEOUT, &mut serve).await {
            result.map_err(io::Error::other)?;
        }
        Ok(())
    }
}

async fn identity_changed(live: &mut crate::reload::Live, chain: &[CertificateDer<'static>]) {
    loop {
        {
            let generation = live.borrow_and_update();
            let current = generation.tls.as_ref().and_then(|tls| tls.kit.as_ref());
            match current {
                Some(current) if current.chain.as_ref() == chain => current.discard_pem(),
                _ => return,
            }
        }
        if live.changed().await.is_err() {
            // Windows drops the sender because configuration reload is disabled.
            pending::<()>().await;
        }
    }
}

impl Endpoint {
    pub(super) fn bind(
        local: net::SocketAddr,
        generation: &Credentials,
    ) -> io::Result<Option<Self>> {
        let Some(identity) = &generation.kit else {
            return Ok(None);
        };
        let socket = net::UdpSocket::bind(local)?;
        let active = Active::new(&socket, identity)?;
        Ok(Some(Self { socket, active }))
    }

    pub(super) async fn serve(self, app: Router, mut live: crate::reload::Live) -> io::Result<()> {
        let Self { socket, mut active } = self;
        loop {
            active.serve_until_rotation(&app, &mut live).await?;
            // The old driver has dropped its duplicate. This socket stays
            // bound while the next driver starts with the latest generation.
            let generation = live
                .borrow()
                .tls
                .clone()
                .expect("TLS listener always has credentials");
            if let Some(identity) = &generation.kit {
                match Active::new(&socket, identity) {
                    Ok(next) => {
                        active = next;
                        continue;
                    }
                    Err(error) => eprintln!("Japka could not initialize quiche: {error}"),
                }
            }
            let endpoint = quinn::Endpoint::new(
                quinn::EndpointConfig::default(),
                Some((*generation.quic).clone()),
                socket,
                Arc::new(quinn::TokioRuntime),
            )?;
            drop(generation);
            return serve_h3_quinn(endpoint, app, live).await;
        }
    }
}

async fn request_on_fixed_identity(request: http_kit::Request, app: Router) -> http_kit::Response {
    let (mut parts, body) = request.into_parts();
    let peer = parts
        .extensions
        .get::<ConnectionInfo>()
        .expect("the HTTP/3 server attaches connection information")
        .peer_addr();
    parts.extensions.insert(ConnectInfo(peer));
    // With one default certificate the router does not require SNI.
    parts.extensions.insert(NegotiatedSni(None));
    let is_head = parts.method == Method::HEAD;
    let request = axum::extract::Request::from_parts(parts, Body::new(body));
    let response = app.oneshot(request).await.unwrap();
    let (mut response, bodyless_status) = h3_response_head(response, is_head);
    if bodyless_status {
        *response.body_mut() = Body::empty();
    }
    crate::plain::kit_response(response)
}
