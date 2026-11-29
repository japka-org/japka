//! Shared HTTP/1 connections and plaintext prior-knowledge HTTP/2 selection.
use crate::{PeerAddr, PlainApp};
use axum::Router;
use http_kit::{Body, FileRegion, Request, Response};
use http_kit_h1::{ServerConfig, ServerConnection, ServerOutcome, Upgraded};
use http_kit_io::{
    BufResult, FromStd, Listener, Read, ReadOwned, SendFile, SpliceRead, SpliceWrite, Split, Timer,
    Write, tokio::Tokio,
};
use hyper_util::{rt::TokioIo, service::TowerToHyperService};
use std::{io, net::SocketAddr, time::Duration};
mod dispatch_workers;
#[cfg(any(windows, target_os = "linux"))]
mod file_writer;
mod header_timer;
pub(crate) mod peer;
mod prefetched;
mod short;
mod workers;
type TcpReadHalf = http_kit_io::ReadHalf<http_kit_io::tokio::TcpStream>;
pub(crate) use dispatch_workers::ConnectionWorkers;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
pub use workers::WorkerReactors;

pub(crate) fn is_transient_accept_error(error: &io::Error) -> bool {
    matches!(
        error.kind(),
        io::ErrorKind::ConnectionRefused
            | io::ErrorKind::ConnectionAborted
            | io::ErrorKind::ConnectionReset
            | io::ErrorKind::Interrupted
            | io::ErrorKind::WouldBlock
    )
}

#[derive(Clone, Copy)]
pub struct Transport {
    pub static_only: bool,
    pub regions: bool,
}

pub(crate) struct Https {
    pub(crate) peer: SocketAddr,
    pub(crate) sni: crate::edge::NegotiatedSni,
    /// The edge has enabled regions on this connection's encrypted writer.
    pub(crate) file_regions: bool,
}

/// Serve HTTP/1 over the TLS transport with the edge's secure Router.
pub(crate) async fn serve_http1<R, W>(
    read: R,
    write: W,
    mut config: ServerConfig,
    app: Router,
    metadata: Https,
) -> io::Result<()>
where
    R: ReadOwned + SpliceRead,
    W: Write + SendFile + SpliceWrite,
{
    let header_timeout = Some(crate::edge::HEADER_READ_TIMEOUT);
    config.read_buffer_size = 1024;
    // Retain Hyper's previous HTTPS request-head capacity.
    config.limits.max_head_size = 408 * 1024;
    config.header_read_timeout = header_timeout;
    config.keep_alive_timeout = header_timeout;
    config.body_read_timeout = None;
    let timer = header_timer::HeaderTimer::default();
    let Https {
        peer,
        sni,
        file_regions,
    } = metadata;
    let transport = Transport {
        static_only: false,
        regions: file_regions,
    };
    #[cfg(target_os = "linux")]
    let write = file_writer::FileWriter { inner: write };
    let activity = std::sync::Arc::new(peer::Activity::default());
    let read = peer::Reader::new(read, bytes::Bytes::new(), activity.clone());
    let serve = serve_h1(read.for_driver(), write, config, &timer, |req| {
        timer.reset();
        let app = app.clone();
        let sni = sni.clone();
        let activity = activity.clone();
        async move {
            let mut req = request(peer, transport, req.map(|body| activity.watch_upload(body)));
            req.extensions_mut().insert(sni);
            req.extensions_mut().insert(activity);
            let response = tower::ServiceExt::oneshot(app, req).await.unwrap();
            crate::edge::normalize_headers(response)
        }
    });
    tokio::select! {
        biased;
        result = serve => result,
        result = read.closed(prefetched::Reader::prefetch) => result,
    }
}

pub async fn serve(
    listener: tokio::net::TcpListener,
    app: PlainApp,
    transport: Transport,
) -> io::Result<()> {
    let listener = Tokio.tcp_listener(listener.into_std()?)?;
    let mut workers = ConnectionWorkers::new(move |(stream, peer)| {
        spawn_socket(stream, peer, app.clone(), transport);
    })?;
    loop {
        let (stream, peer) = match listener.accept().await {
            Ok(accepted) => accepted,
            Err(error) if is_transient_accept_error(&error) => continue,
            Err(error) => {
                eprintln!("Plaintext accept error: {error}");
                tokio::time::sleep(Duration::from_millis(50)).await;
                continue;
            }
        };
        workers.dispatch((stream, peer))?;
    }
}

fn spawn_socket(
    stream: http_kit_io::tokio::TcpStream,
    peer: SocketAddr,
    app: PlainApp,
    transport: Transport,
) {
    tokio::task::spawn_local(async move {
        let _ = serve_socket(stream, peer, app, transport).await;
    });
}

async fn serve_socket(
    stream: http_kit_io::tokio::TcpStream,
    peer: SocketAddr,
    app: PlainApp,
    transport: Transport,
) -> io::Result<()> {
    stream.get_ref().set_nodelay(true)?;
    let mut config = ServerConfig::default();
    config.read_buffer_size = 1024;
    if !transport.regions && !transport.static_only {
        // Retain the former public HTTP/1 listener's request limits.
        config.limits.max_head_size = 408 * 1024;
        config.body_read_timeout = None;
    }
    let idle = config.keep_alive_timeout.unwrap();
    let mut pending = bytes::BytesMut::with_capacity(1024);
    let preface_timeout = idle.min(Duration::from_secs(30));
    match tokio::time::timeout(preface_timeout, sniff_h2(stream.get_ref(), &mut pending)).await {
        Ok(Ok(Sniff::Http2)) => {
            let service = tower::ServiceBuilder::new()
                .map_request(move |mut req: hyper::Request<_>| {
                    req.extensions_mut().insert(PeerAddr(peer));
                    if transport.static_only {
                        req.extensions_mut().insert(Transport {
                            regions: false,
                            static_only: true,
                        });
                    }
                    req
                })
                .service(app.router.into_service::<hyper::body::Incoming>());
            // Replay the bytes consumed during protocol detection before reading the socket.
            let mut socket = stream.into_inner();
            let (read, write) = socket.split();
            let io = tokio::io::join(pending.as_ref().chain(read), write);
            return crate::edge::h2_builder()
                .serve_connection(TokioIo::new(io), TowerToHyperService::new(service))
                .await
                .map_err(io::Error::other);
        }
        Ok(Ok(Sniff::Closed)) => return Ok(()),
        Ok(Ok(Sniff::Http1)) => {}
        Ok(Err(error)) => return Err(error),
        Err(_) => return Ok(()),
    }
    if !transport.regions {
        let (read, write) = stream.split();
        if !transport.static_only {
            return Box::pin(serve_buffered_h1(
                read,
                write,
                config,
                app,
                peer,
                transport,
                pending.freeze(),
            ))
            .await;
        }
        return serve_socket_h1(read, write, peer, app, transport, config, pending).await;
    }
    #[cfg(windows)]
    let socket = crate::transmitfile::socket(stream.get_ref())?;
    let (read, write) = stream.split();
    #[cfg(any(windows, target_os = "linux"))]
    let write = file_writer::FileWriter {
        inner: write,
        #[cfg(windows)]
        socket,
    };
    serve_socket_h1(read, write, peer, app, transport, config, pending).await
}

async fn serve_socket_h1<W: Write + SendFile + SpliceWrite>(
    read: TcpReadHalf,
    write: W,
    peer: SocketAddr,
    app: PlainApp,
    transport: Transport,
    config: ServerConfig,
    pending: bytes::BytesMut,
) -> io::Result<()> {
    if transport.static_only {
        return serve_short_and_full((read, write), peer, app, transport, config, pending, None)
            .await;
    }
    let activity = std::sync::Arc::new(peer::Activity::default());
    let read = peer::Reader::new(read, bytes::Bytes::new(), activity.clone());
    let serve = serve_short_and_full(
        (read.for_driver(), write),
        peer,
        app,
        transport,
        config,
        pending,
        Some(&activity),
    );
    tokio::select! {
        biased;
        result = serve => result,
        result = read.closed(prefetched::Reader::prefetch_tcp) => result,
    }
}

async fn serve_short_and_full<R, W>(
    (mut read, mut write): (R, W),
    peer: SocketAddr,
    app: PlainApp,
    transport: Transport,
    config: ServerConfig,
    mut pending: bytes::BytesMut,
    activity: Option<&std::sync::Arc<peer::Activity>>,
) -> io::Result<()>
where
    R: ReadOwned + SpliceRead,
    W: Write + SendFile + SpliceWrite,
{
    let idle = config.keep_alive_timeout.unwrap();
    loop {
        if pending.is_empty() {
            pending.reserve(1024);
            let BufResult(result, returned) =
                tokio::time::timeout(idle, read.read(pending)).await?;
            pending = returned;
            if result? == 0 {
                return Ok(());
            }
        }
        // Keep the transient exchange state out of each parked task.
        match Box::pin(short::short_request(
            &mut pending,
            &mut write,
            app.clone(),
            peer,
            transport,
            &config.limits,
            activity,
        ))
        .await?
        {
            Some(true) => continue,
            Some(false) => return Ok(()),
            None => break,
        }
    }
    let read = prefetched::Reader::new(pending.freeze(), read);
    Box::pin(serve_h1(read, write, config, Tokio, |req| {
        dispatch(app.clone(), peer, transport, req, activity)
    }))
    .await
}

async fn serve_buffered_h1<W>(
    read: TcpReadHalf,
    write: W,
    config: ServerConfig,
    app: PlainApp,
    peer: SocketAddr,
    transport: Transport,
    pending: bytes::Bytes,
) -> io::Result<()>
where
    W: Write + SendFile + SpliceWrite,
{
    let timer = header_timer::HeaderTimer::default();
    let activity = std::sync::Arc::new(peer::Activity::default());
    let read = peer::Reader::new(read, pending, activity.clone());
    let serve = serve_h1(read.for_driver(), write, config, &timer, |req| {
        timer.reset();
        dispatch(app.clone(), peer, transport, req, Some(&activity))
    });
    tokio::select! {
        biased;
        result = serve => result,
        result = read.closed(prefetched::Reader::prefetch_tcp) => result,
    }
}

async fn serve_h1<R, W, T, F>(
    read: R,
    write: W,
    config: ServerConfig,
    timer: T,
    service: impl Fn(Request) -> F,
) -> io::Result<()>
where
    R: ReadOwned + SpliceRead,
    W: Write + SendFile + SpliceWrite,
    T: Timer,
    F: Future<Output = axum::response::Response>,
{
    let connection = ServerConnection::new(read, write, timer, config);
    if let ServerOutcome::Upgraded {
        upgraded,
        mut response,
    } = connection
        .serve(&|req| Box::pin(respond(service(req))))
        .await
        .map_err(io::Error::other)?
        && let Some((upstream, _lease)) = response
            .extensions
            .remove::<crate::websocket::Tunnel>()
            .and_then(|t| t.take())
    {
        relay(
            upgraded,
            TokioIo::new(upstream.await.map_err(io::Error::other)?),
        )
        .await?;
    }
    Ok(())
}

enum Sniff {
    Http1,
    Http2,
    Closed,
}

async fn sniff_h2(
    socket: &tokio::net::TcpStream,
    pending: &mut bytes::BytesMut,
) -> io::Result<Sniff> {
    const PREFACE: &[u8] = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n";
    loop {
        socket.readable().await?;
        let n = match socket.try_read_buf(pending) {
            Ok(n) => n,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => continue,
            Err(e) => return Err(e),
        };
        if n == 0 {
            return Ok(if pending.is_empty() {
                Sniff::Closed
            } else {
                Sniff::Http1
            });
        }
        let check_len = pending.len().min(PREFACE.len());
        if pending[..check_len] != PREFACE[..check_len] {
            return Ok(Sniff::Http1);
        }
        if pending.len() >= PREFACE.len() {
            return Ok(Sniff::Http2);
        }
    }
}

async fn relay<R: Read, W: Write>(
    mut client: Upgraded<R, W>,
    origin: TokioIo<hyper::upgrade::Upgraded>,
) -> io::Result<()> {
    let (mut read, mut write) = tokio::io::split(origin);
    let uplink = async {
        write.write_all(&client.read_buf).await?;
        let mut buf = Vec::with_capacity(16384);
        loop {
            let BufResult(n, returned) = client.read.read(buf).await;
            buf = returned;
            let n = n?;
            if n == 0 {
                break;
            }
            write.write_all(&buf[..n]).await?;
        }
        write.shutdown().await
    };
    let downlink = async {
        let mut buf = vec![0u8; 16384];
        loop {
            buf.resize(16384, 0);
            let n = read.read(&mut buf).await?;
            if n == 0 {
                break;
            }
            buf.truncate(n);
            let BufResult(result, returned) = client.write.write_all(buf).await;
            result?;
            client.write.flush().await?;
            buf = returned;
        }
        client.write.shutdown().await
    };
    tokio::try_join!(uplink, downlink)?;
    Ok(())
}

async fn dispatch(
    app: PlainApp,
    peer: SocketAddr,
    transport: Transport,
    req: Request,
    activity: Option<&std::sync::Arc<peer::Activity>>,
) -> axum::response::Response {
    let req = if let Some(activity) = activity {
        let mut req = request(peer, transport, req.map(|body| activity.watch_upload(body)));
        req.extensions_mut().insert(activity.clone());
        req
    } else {
        request(peer, transport, req)
    };
    crate::edge::normalize_headers(app.respond(req).await)
}

fn request(peer: SocketAddr, transport: Transport, req: Request) -> axum::extract::Request {
    let (mut parts, incoming) = req.into_parts();
    parts.extensions.insert(PeerAddr(peer));
    parts.extensions.insert(transport);
    parts.extensions.insert(crate::websocket::KitUpgrade);
    axum::extract::Request::from_parts(parts, axum::body::Body::new(incoming))
}

async fn respond(response: impl Future<Output = axum::response::Response>) -> Response {
    kit_response(response.await)
}

pub(crate) fn kit_response(response: axum::response::Response) -> Response {
    let (mut parts, body) = response.into_parts();
    let body = match parts.extensions.remove::<FileRegion>() {
        // The full encoder's file-send API takes usize, even when HTTP framing
        // can describe a larger region. Stream such files in bounded chunks.
        Some(region) if usize::try_from(region.len()).is_err() => {
            Body::from_stream(region.into_stream())
        }
        Some(region) => Body::from_file_region(region),
        // An implicit zero length is invalid on 204 and can misdescribe a
        // nonempty representation on 304. Kit would infer it on HEAD.
        None if matches!(
            parts.status,
            axum::http::StatusCode::NO_CONTENT | axum::http::StatusCode::NOT_MODIFIED
        ) =>
        {
            Body::from_stream(futures_util::stream::empty::<io::Result<bytes::Bytes>>())
        }
        None if axum::body::HttpBody::is_end_stream(&body) => Body::empty(),
        None => {
            use http_body_util::{BodyExt, BodyStream, StreamBody};
            // Axum bodies are Send. Wrap their frame stream for http-kit's Sync body.
            let frames = sync_wrapper::SyncStream::new(BodyStream::new(body));
            Body::new(StreamBody::new(frames).map_err(io::Error::other))
        }
    };
    Response::from_parts(parts, body)
}
