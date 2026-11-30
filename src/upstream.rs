//! Outbound HTTP transport and optional health probes.
use super::*;
use axum::http::uri::Scheme;
use http_kit_tls::rustls::{
    self, RootCertStore,
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
};
use hyper_rustls::{ConfigBuilderExt, HttpsConnector, HttpsConnectorBuilder};
use std::{error::Error, sync::atomic::AtomicBool};
use tokio::time::{Instant, timeout_at};

pub struct Endpoint {
    pub scheme: Scheme,
    pub authority: Authority,
    host_header: header::HeaderValue,
}

impl Endpoint {
    pub fn parse(value: &str) -> io::Result<Self> {
        let (scheme, authority) = match value.split_once("://") {
            Some(("https", rest)) => (Scheme::HTTPS, rest.strip_suffix('/').unwrap_or(rest)),
            Some(("http", rest)) => (Scheme::HTTP, rest.strip_suffix('/').unwrap_or(rest)),
            Some(_) => return Err(io::Error::other("unsupported upstream scheme")),
            None => (Scheme::HTTP, value),
        };
        let authority: Authority = authority.parse().map_err(io::Error::other)?;
        if authority.as_str().contains('@')
            || authority.host().is_empty()
            || (authority.as_str().len() > authority.host().len() && authority.port_u16().is_none())
        {
            return Err(io::Error::other("invalid upstream authority"));
        }
        let host_header =
            header::HeaderValue::from_str(authority.as_str()).map_err(io::Error::other)?;
        Ok(Self {
            scheme,
            authority,
            host_header,
        })
    }
}

pub enum RequestError {
    InvalidUri,
    Connect(hyper_util::client::legacy::Error),
    Exchange(hyper_util::client::legacy::Error),
    Timeout,
}

impl From<hyper_util::client::legacy::Error> for RequestError {
    fn from(value: hyper_util::client::legacy::Error) -> Self {
        if value.is_connect() {
            Self::Connect(value)
        } else {
            Self::Exchange(value)
        }
    }
}

pub fn tls_diagnostic(mut error: &(dyn Error + 'static)) -> Option<&'static str> {
    use rustls::{AlertDescription, CertificateError};

    loop {
        if let Some(error) = error.downcast_ref::<rustls::Error>() {
            return Some(match error {
                rustls::Error::InvalidCertificate(certificate) => match certificate {
                    CertificateError::UnknownIssuer => "certificate issuer is not trusted",
                    CertificateError::NotValidForName
                    | CertificateError::NotValidForNameContext { .. } => {
                        "certificate does not match the upstream hostname"
                    }
                    CertificateError::Expired | CertificateError::ExpiredContext { .. } => {
                        "certificate has expired"
                    }
                    CertificateError::NotValidYet | CertificateError::NotValidYetContext { .. } => {
                        "certificate is not yet valid"
                    }
                    CertificateError::Revoked => "certificate has been revoked",
                    _ => "certificate verification failed",
                },
                rustls::Error::AlertReceived(AlertDescription::CertificateRequired) => {
                    "upstream requires a client certificate"
                }
                rustls::Error::AlertReceived(AlertDescription::UnknownCA) => {
                    "upstream does not trust the client certificate issuer"
                }
                rustls::Error::AlertReceived(AlertDescription::BadCertificate) => {
                    "upstream rejected the client certificate"
                }
                rustls::Error::AlertReceived(_) => "upstream sent a TLS alert",
                rustls::Error::PeerIncompatible(_) => "upstream TLS settings are incompatible",
                _ => "upstream TLS connection failed",
            });
        }
        // io::Error's source can skip over its wrapped error. Inspect the inner error directly.
        error = error
            .downcast_ref::<io::Error>()
            .and_then(io::Error::get_ref)
            .map(|inner| inner as &dyn Error)
            .or_else(|| error.source())?;
    }
}

pub enum Transport {
    Plain(Client<HttpConnector, Body>),
    Secure(Client<HttpsConnector<HttpConnector>, Body>),
}

const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_IDLE_PER_HOST: usize = 64;

impl Transport {
    fn build_tls_config() -> io::Result<rustls::ClientConfig> {
        let tls = rustls::ClientConfig::builder_with_provider(Arc::new(
            rustls::crypto::ring::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .map_err(io::Error::other)?;
        let tls = if let Some(ca) = env::var_os("JAPKA_UPSTREAM_CA") {
            let mut roots = RootCertStore::empty();
            for cert in CertificateDer::pem_file_iter(&ca).map_err(|e| {
                io::Error::other(format!("JAPKA_UPSTREAM_CA ({}): {e}", ca.to_string_lossy()))
            })? {
                roots
                    .add(cert.map_err(|e| {
                        io::Error::other(format!(
                            "JAPKA_UPSTREAM_CA ({}): {e}",
                            ca.to_string_lossy()
                        ))
                    })?)
                    .map_err(|e| io::Error::other(format!("JAPKA_UPSTREAM_CA: {e}")))?;
            }
            if roots.is_empty() {
                return Err(io::Error::other(
                    "JAPKA_UPSTREAM_CA contains no certificates",
                ));
            }
            tls.with_root_certificates(roots)
        } else {
            tls.with_native_roots()?
        };
        let tls = match (
            env::var_os("JAPKA_UPSTREAM_CERT"),
            env::var_os("JAPKA_UPSTREAM_KEY"),
        ) {
            (Some(cert), Some(key)) => tls
                .with_client_auth_cert(
                    CertificateDer::pem_file_iter(&cert)
                        .map_err(|e| {
                            io::Error::other(format!(
                                "JAPKA_UPSTREAM_CERT ({}): {e}",
                                cert.to_string_lossy()
                            ))
                        })?
                        .collect::<Result<Vec<_>, _>>()
                        .map_err(|e| {
                            io::Error::other(format!(
                                "JAPKA_UPSTREAM_CERT ({}): {e}",
                                cert.to_string_lossy()
                            ))
                        })?,
                    PrivateKeyDer::from_pem_file(&key).map_err(|e| {
                        io::Error::other(format!(
                            "JAPKA_UPSTREAM_KEY ({}): {e}",
                            key.to_string_lossy()
                        ))
                    })?,
                )
                .map_err(|e| io::Error::other(format!("JAPKA_UPSTREAM_CERT/KEY: {e}")))?,
            (None, None) => tls.with_no_client_auth(),
            _ => {
                return Err(io::Error::other(
                    "set JAPKA_UPSTREAM_CERT and JAPKA_UPSTREAM_KEY together",
                ));
            }
        };
        Ok(tls)
    }

    pub fn explicit_tls_config() -> io::Result<Option<rustls::ClientConfig>> {
        if env::var_os("JAPKA_UPSTREAM_CA").is_some()
            || env::var_os("JAPKA_UPSTREAM_CERT").is_some()
            || env::var_os("JAPKA_UPSTREAM_KEY").is_some()
        {
            return Self::build_tls_config().map(Some);
        }
        Ok(None)
    }

    pub fn new(peers: &[Endpoint], tls: &mut Option<rustls::ClientConfig>) -> io::Result<Self> {
        let mut builder = Client::builder(TokioExecutor::new());
        builder
            .pool_max_idle_per_host(MAX_IDLE_PER_HOST)
            .pool_timer(hyper_util::rt::TokioTimer::new());
        let mut http = HttpConnector::new();
        http.set_connect_timeout(Some(CONNECT_TIMEOUT));
        http.set_nodelay(true);
        if peers.iter().all(|p| p.scheme == Scheme::HTTP) {
            return Ok(Self::Plain(builder.build(http)));
        }
        http.enforce_http(false);
        let tls = match tls {
            Some(config) => config,
            None => tls.insert(Self::build_tls_config()?),
        };
        let connector = HttpsConnectorBuilder::new()
            .with_tls_config(tls.clone())
            .https_or_http()
            .enable_http1()
            .wrap_connector(http);
        Ok(Self::Secure(builder.build(connector)))
    }

    pub async fn send(
        &self,
        peer: &Endpoint,
        mut req: Request,
        preserved_host: Option<&Authority>,
        deadline: Instant,
    ) -> Result<hyper::Response<hyper::body::Incoming>, RequestError> {
        let host = match preserved_host {
            Some(authority) => header::HeaderValue::from_str(authority.as_str())
                .map_err(|_| RequestError::InvalidUri)?,
            None => peer.host_header.clone(),
        };
        req.headers_mut().insert(header::HOST, host);
        let mut parts = std::mem::take(req.uri_mut()).into_parts();
        parts.scheme = Some(peer.scheme.clone());
        parts.authority = Some(peer.authority.clone());
        *req.uri_mut() = Uri::from_parts(parts).map_err(|_| RequestError::InvalidUri)?;
        timeout_at(deadline, self.request(req))
            .await
            .map_err(|_| RequestError::Timeout)?
    }

    async fn request(
        &self,
        req: Request,
    ) -> Result<hyper::Response<hyper::body::Incoming>, RequestError> {
        match self {
            Self::Plain(client) => client.request(req).await.map_err(Into::into),
            Self::Secure(client) => client.request(req).await.map_err(Into::into),
        }
    }
}

pub struct Health {
    interval: Duration,
    path: Option<axum::http::uri::PathAndQuery>,
}

impl Health {
    pub(crate) fn new(seconds: u32, path: Option<axum::http::uri::PathAndQuery>) -> Option<Self> {
        (seconds != 0).then_some(Self {
            interval: Duration::from_secs(seconds.into()),
            path,
        })
    }

    pub fn start(&self, pool: &Arc<Pool>) -> Vec<tokio::task::AbortHandle> {
        let mut tasks = Vec::new();
        for i in 0..pool.servers.len() {
            let (pool, interval, path) = (pool.clone(), self.interval, self.path.clone());
            let task = tokio::spawn(async move {
                let peer = &pool.servers[i];
                loop {
                    let probe = async {
                        if let Some(path) = &path {
                            let uri = Uri::builder()
                                .scheme(peer.scheme.clone())
                                .authority(peer.authority.clone())
                                .path_and_query(path.clone())
                                .build()
                                .expect("validated health URI");
                            let req = Request::builder()
                                .uri(uri)
                                .header(header::HOST, peer.host_header.clone())
                                .body(Body::empty())
                                .unwrap();
                            pool.client
                                .request(req)
                                .await
                                .is_ok_and(|r| r.status().is_success())
                        } else {
                            let port = peer.authority.port_u16().unwrap_or(
                                if peer.scheme == Scheme::HTTPS {
                                    443
                                } else {
                                    80
                                },
                            );
                            let host = peer
                                .authority
                                .host()
                                .trim_start_matches('[')
                                .trim_end_matches(']');
                            tokio::net::TcpStream::connect((host, port)).await.is_ok()
                        }
                    };
                    let healthy = tokio::time::timeout(Duration::from_secs(2), probe)
                        .await
                        .unwrap_or(false);
                    pool.healthy[i].store(healthy, Ordering::Relaxed);
                    tokio::time::sleep(interval).await;
                }
            });
            tasks.push(task.abort_handle());
        }
        tasks
    }
}

impl Pool {
    pub fn select(self: &Arc<Self>, exclude: Option<usize>) -> Option<(usize, Option<Lease>)> {
        let len = self.servers.len();
        let start = self.next.fetch_add(1, Ordering::Relaxed) % len;
        if exclude.is_none() && self.healthy.is_empty() && self.active.is_none() {
            return Some((start, None));
        }
        let mut eligible = (0..len).map(|n| (n + start) % len).filter(|&i| {
            Some(i) != exclude
                && self
                    .healthy
                    .get(i)
                    .is_none_or(|v: &AtomicBool| v.load(Ordering::Relaxed))
        });
        if let Some(active) = &self.active {
            let mut counts = active.lock().unwrap_or_else(|e| e.into_inner());
            let i = eligible.min_by_key(|&i| counts[i])?;
            counts[i] += 1;
            Some((i, Some(Lease(self.clone(), i))))
        } else {
            eligible.next().map(|i| (i, None))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::AsyncReadExt;

    #[tokio::test]
    async fn send_rejects_a_target_without_a_path_before_sending() {
        let peer = Endpoint::parse("127.0.0.1:80").unwrap();
        let transport = Transport::new(std::slice::from_ref(&peer), &mut None).unwrap();
        let req = Request::builder()
            .uri("incoming.example:80")
            .body(Body::empty())
            .unwrap();

        let result = transport.send(&peer, req, None, Instant::now()).await;
        assert!(matches!(result, Err(RequestError::InvalidUri)));
    }

    #[tokio::test]
    async fn send_observes_the_supplied_deadline() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let peer = Endpoint::parse(&listener.local_addr().unwrap().to_string()).unwrap();
        let transport = Transport::new(std::slice::from_ref(&peer), &mut None).unwrap();
        let req = Request::builder()
            .uri("/item?x=1&x=2")
            .body(Body::empty())
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(10);

        let (result, _stream) = timeout_at(deadline + Duration::from_secs(1), async {
            tokio::join!(transport.send(&peer, req, None, deadline), async {
                let (mut stream, _) = listener.accept().await.unwrap();
                stream.read_u8().await.unwrap();
                // Stall after the request arrives and keep the socket open through the deadline.
                tokio::time::pause();
                stream
            })
        })
        .await
        .expect("send should finish by the supplied deadline");
        assert!(matches!(result, Err(RequestError::Timeout)));
        tokio::time::resume();
    }
}
