//! Release Hyper's exchange buffers between spaced HTTPS HTTP/1.1 requests.
//! Nearby requests hand off permanently to full Hyper to avoid rebuilding its driver
//! during a burst. Peeking leaves decrypted bytes in rustls for the driver that takes over.

use super::HEADER_READ_TIMEOUT;
use axum::{
    body::Body,
    http::{Method, Version, header},
};
use hyper::{
    body::Incoming,
    rt::{Sleep, Timer},
    server::conn::http1::Builder,
    service::Service,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use std::{
    convert::Infallible,
    future::{Future, poll_fn},
    io,
    pin::Pin,
    sync::{
        Mutex,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context, Poll, ready},
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncBufRead, AsyncRead, AsyncWrite, AsyncWriteExt, ReadBuf},
    net::TcpStream,
    time::timeout_at,
};
use tokio_rustls::server::TlsStream;

// Keep a single Hyper driver for a connection that is actively exchanging requests.
const HOT_INTERVAL: Duration = Duration::from_millis(2);

type Error = Box<dyn std::error::Error + Send + Sync>;

pub(super) async fn shortcut<S>(
    stream: &mut TlsStream<TcpStream>,
    service: &S,
) -> Result<Option<Instant>, Error>
where
    S: Service<hyper::Request<Incoming>, Response = hyper::Response<Body>, Error = Infallible>
        + Clone,
{
    let mut reused = false;
    loop {
        let started = TokioTimer::new().now();
        let deadline = started + HEADER_READ_TIMEOUT;
        let peek = poll_fn(|cx| match Pin::new(&mut *stream).poll_fill_buf(cx) {
            Poll::Ready(Ok(bytes)) => {
                let hot = reused && TokioTimer::new().now().duration_since(started) < HOT_INTERVAL;
                Poll::Ready(Ok((bytes.len(), !hot && one_request(bytes))))
            }
            Poll::Ready(Err(error)) if error.kind() == io::ErrorKind::UnexpectedEof => {
                Poll::Ready(Ok((0, false)))
            }
            Poll::Ready(Err(error)) => Poll::Ready(Err(error)),
            Poll::Pending => {
                flush_tls_control(stream, cx)?;
                Poll::Pending
            }
        });
        let (len, short) = timeout_at(deadline.into(), peek).await.map_err(|_| {
            io::Error::new(io::ErrorKind::TimedOut, "read header from client timeout")
        })??;
        if len == 0 {
            stream.shutdown().await?;
            return Ok(None);
        }
        if !short {
            return Ok(Some(deadline));
        }
        if !Box::pin(exchange(stream, service, len)).await? {
            return Ok(None);
        }
        reused = true;
    }
}

pub(super) fn full_builder(deadline: Instant) -> Builder {
    let mut builder = Builder::new();
    builder
        .header_read_timeout(HEADER_READ_TIMEOUT)
        .timer(HeaderTimer {
            first: AtomicBool::new(true),
            deadline,
        });
    builder
}

fn flush_tls_control(stream: &mut TlsStream<TcpStream>, cx: &mut Context<'_>) -> io::Result<()> {
    // Reading can queue replies to TLS control messages even without HTTP data.
    if stream.get_ref().1.wants_write()
        && let Poll::Ready(result) = Pin::new(stream).poll_flush(cx)
    {
        result?;
    }
    Ok(())
}

fn one_request(bytes: &[u8]) -> bool {
    if bytes.len() > 4096 || !bytes.ends_with(b"\r\n\r\n") {
        return false;
    }
    // Classify only. Hyper parses the original bytes and serves the response.
    use http_kit_h1::proto::{BodyKind, parse_request_head};
    let mut copy = bytes::BytesMut::from(bytes);
    let Ok(Some(request)) = parse_request_head(&mut copy, &Default::default()) else {
        return false;
    };
    let parts = request.parts;
    copy.is_empty()
        && request.body == BodyKind::Empty
        && request.keep_alive
        && ordinary_connection(&parts.headers)
        && matches!(parts.method, Method::GET | Method::HEAD)
        && parts.version == Version::HTTP_11
        && parts.uri.path().starts_with('/')
        && parts.uri.scheme().is_none()
        && parts.uri.authority().is_none()
        && [
            header::UPGRADE,
            header::EXPECT,
            header::CONTENT_LENGTH,
            header::TRANSFER_ENCODING,
        ]
        .iter()
        .all(|name| !parts.headers.contains_key(name))
}

fn ordinary_connection(headers: &axum::http::HeaderMap) -> bool {
    let mut values = headers.get_all(header::CONNECTION).into_iter();
    values
        .next()
        .is_none_or(|value| value.as_bytes().eq_ignore_ascii_case(b"keep-alive"))
        && values.next().is_none()
}

// The first full-driver read inherits the deadline from the TLS peek.
struct HeaderTimer {
    first: AtomicBool,
    deadline: Instant,
}

impl Timer for HeaderTimer {
    fn now(&self) -> Instant {
        TokioTimer::new().now()
    }

    fn sleep(&self, duration: Duration) -> Pin<Box<dyn Sleep>> {
        self.sleep_until(self.now() + duration)
    }

    fn sleep_until(&self, deadline: Instant) -> Pin<Box<dyn Sleep>> {
        let deadline = if self.first.swap(false, Ordering::Relaxed) {
            deadline.min(self.deadline)
        } else {
            deadline
        };
        TokioTimer::new().sleep_until(deadline)
    }
}

async fn exchange<S>(
    stream: &mut TlsStream<TcpStream>,
    service: &S,
    len: usize,
) -> Result<bool, Error>
where
    S: Service<hyper::Request<Incoming>, Response = hyper::Response<Body>, Error = Infallible>
        + Clone,
{
    // Both handles are polled serially here. The lock is released before yielding.
    let state = Mutex::new(Exchange {
        stream,
        remaining: len,
        synthetic_eof: false,
        closing: false,
        read_ahead: false,
        peer_error: None,
    });
    let mut conn = Builder::new()
        .header_read_timeout(None)
        .half_close(true)
        .serve_connection(TokioIo::new(ExchangeIo(&state)), service.clone());
    poll_fn(|cx| {
        let started = {
            let mut state = state.lock().unwrap();
            state.check_peer(cx)?;
            state.remaining == 0
        };
        let result = Pin::new(&mut conn).poll(cx);
        if !started && let Some(error) = state.lock().unwrap().peer_error.take() {
            return Poll::Ready(Err(error.into()));
        }
        result.map_err(Error::from)
    })
    .await?;
    Ok(state.lock().unwrap().synthetic_eof)
}

struct Exchange<'a> {
    stream: &'a mut TlsStream<TcpStream>,
    remaining: usize,
    synthetic_eof: bool,
    closing: bool,
    read_ahead: bool,
    peer_error: Option<io::Error>,
}

impl Exchange<'_> {
    fn check_peer(&mut self, cx: &mut Context<'_>) -> io::Result<()> {
        if self.remaining == 0 && !self.closing && !self.read_ahead {
            match Pin::new(&mut *self.stream).poll_fill_buf(cx) {
                Poll::Ready(Ok([])) => return Err(io::Error::from(io::ErrorKind::UnexpectedEof)),
                Poll::Ready(Ok(_)) => self.read_ahead = true,
                Poll::Ready(Err(error)) => return Err(error),
                Poll::Pending => flush_tls_control(self.stream, cx)?,
            }
        }
        Ok(())
    }
}

struct ExchangeIo<'a, 'stream>(&'a Mutex<Exchange<'stream>>);

impl AsyncRead for ExchangeIo<'_, '_> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        dest: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let mut state = self.0.lock().unwrap();
        if state.peer_error.is_some() {
            return Poll::Pending;
        }
        let remaining = state.remaining;
        if remaining == 0 {
            // Hyper's documented half-close mode completes the response before
            // ending its exchange. The next request remains in the TLS stream.
            state.synthetic_eof = true;
            return Poll::Ready(Ok(()));
        }
        let mut stream = Pin::new(&mut *state.stream);
        let source = ready!(stream.as_mut().poll_fill_buf(cx))?;
        let len = remaining.min(dest.remaining()).min(source.len());
        let filled = dest.filled().len();
        dest.put_slice(&source[..len]);
        stream.consume(len);
        state.remaining -= len;
        // Observe a queued close or error before Hyper can dispatch the request.
        if let Err(error) = state.check_peer(cx) {
            dest.set_filled(filled);
            state.peer_error = Some(error);
            return Poll::Pending;
        }
        Poll::Ready(Ok(()))
    }
}

impl AsyncWrite for ExchangeIo<'_, '_> {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        data: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut *self.0.lock().unwrap().stream).poll_write(cx, data)
    }

    fn poll_write_vectored(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        data: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut *self.0.lock().unwrap().stream).poll_write_vectored(cx, data)
    }

    fn is_write_vectored(&self) -> bool {
        self.0.lock().unwrap().stream.is_write_vectored()
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut *self.0.lock().unwrap().stream).poll_flush(cx)
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let mut state = self.0.lock().unwrap();
        state.closing = true;
        if state.synthetic_eof {
            Poll::Ready(Ok(()))
        } else {
            Pin::new(&mut *state.stream).poll_shutdown(cx)
        }
    }
}
