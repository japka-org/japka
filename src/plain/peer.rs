//! Observe peer closure while an HTTP/1 response is pending.
use super::prefetched;
use bytes::Bytes;
use http_kit_io::{BufResult, IoBufMut, Read, ReadOwned, Received, SpliceRead};
use std::{
    io,
    rc::Rc,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
};
use tokio::sync::{Mutex, Notify};

pub(super) const MAX_PREFETCH: usize = 8 * 1024;

#[derive(Default)]
pub(super) struct Activity {
    responding: AtomicBool,
    disconnected: AtomicBool,
    changed: Notify,
}

impl Activity {
    fn begin(self: &Arc<Self>) -> ResponseGuard {
        self.responding.store(true, Ordering::Relaxed);
        self.changed.notify_one();
        ResponseGuard(self.clone())
    }

    fn is_responding(&self) -> bool {
        self.responding.load(Ordering::Relaxed)
    }

    pub(super) async fn respond(
        self: &Arc<Self>,
        watch: bool,
        response: impl Future<Output = axum::response::Response>,
    ) -> axum::response::Response {
        use axum::body::{Body, HttpBody};
        use http_body_util::BodyExt;
        // The tunnel owns both halves after an upgrade.
        let guard = watch.then(|| self.begin());
        let response = response.await;
        if let Some(guard) = guard
            && !response.body().is_end_stream()
        {
            response.map(|body| {
                Body::new(body.map_frame(move |frame| {
                    let _hold = &guard;
                    frame
                }))
            })
        } else {
            response
        }
    }
}

struct ResponseGuard(Arc<Activity>);

impl Drop for ResponseGuard {
    fn drop(&mut self) {
        self.0.responding.store(false, Ordering::Relaxed);
        self.0.changed.notify_one();
    }
}

pub(super) struct Reader<R> {
    inner: Rc<Mutex<prefetched::Reader<R>>>,
    activity: Arc<Activity>,
    close_on_eof: bool,
}

impl<R: Read> Reader<R> {
    pub(super) fn new(
        read: R,
        pending: Bytes,
        activity: Arc<Activity>,
        close_on_eof: bool,
    ) -> Self {
        Self {
            inner: Rc::new(Mutex::new(prefetched::Reader::new(pending, read))),
            activity,
            close_on_eof,
        }
    }

    pub(super) fn for_driver(&self) -> Self {
        Self {
            inner: self.inner.clone(),
            activity: self.activity.clone(),
            close_on_eof: self.close_on_eof,
        }
    }

    pub(super) async fn closed(&self) -> io::Result<()> {
        let activity = &self.activity;
        loop {
            if activity.disconnected.load(Ordering::Relaxed) {
                return Ok(());
            }
            if !activity.is_responding() {
                activity.changed.notified().await;
                continue;
            }
            let mut read = self.inner.lock().await;
            let remaining = MAX_PREFETCH.saturating_sub(read.pending_len());
            if !activity.is_responding() || remaining == 0 {
                drop(read);
                activity.changed.notified().await;
                continue;
            }
            let n = tokio::select! {
                biased;
                _ = activity.changed.notified() => continue,
                result = read.prefetch(remaining.min(1024)) => result?,
            };
            if n == 0 {
                // The driver can also have private read-ahead. Only bytes
                // still in this wrapper are visible to the watcher.
                if self.close_on_eof && read.pending_len() == 0 {
                    return Ok(());
                }
                // Let the driver drain known pipelined bytes. TLS also
                // allows an EOF when nothing remains in this wrapper.
                drop(read);
                return std::future::pending().await;
            }
        }
    }
}

impl<R: Read> Read for Reader<R> {
    async fn read<B: IoBufMut>(&mut self, buf: B) -> BufResult<usize, B> {
        self.activity.changed.notify_one();
        let result = self.inner.lock().await.read(buf).await;
        if self.close_on_eof
            && self.activity.is_responding()
            && !matches!(result.0, Ok(n) if n != 0)
        {
            // The body pump may observe closure before the response watcher.
            self.activity.disconnected.store(true, Ordering::Relaxed);
            self.activity.changed.notify_one();
        }
        result
    }
}

impl<R: Read> ReadOwned for Reader<R> {
    type Buf = Bytes;

    async fn read_owned(&mut self) -> io::Result<Received<Self::Buf>> {
        // Release a pending probe before we wait for its lock.
        self.activity.changed.notify_one();
        self.inner.lock().await.read_owned().await
    }
}

impl<R: SpliceRead> SpliceRead for Reader<R> {
    #[cfg(any(target_os = "linux", target_os = "android"))]
    fn can_splice(&self) -> bool {
        !self.close_on_eof && self.inner.try_lock().is_ok_and(|read| read.can_splice())
    }

    #[cfg(any(target_os = "linux", target_os = "android"))]
    async fn splice_to_pipe(
        &mut self,
        pipe: http_kit_io::splice::Pipe,
        max: usize,
    ) -> Result<http_kit_io::splice::Spliced, (io::Error, http_kit_io::splice::Pipe)> {
        self.activity.changed.notify_one();
        self.inner.lock().await.splice_to_pipe(pipe, max).await
    }
}
