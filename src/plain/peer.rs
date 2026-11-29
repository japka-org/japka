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

const MAX_PREFETCH: usize = 8 * 1024;

#[derive(Default)]
pub(super) struct Activity {
    responding: AtomicBool,
    upload_failed: AtomicBool,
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

    pub(super) fn watch_upload(self: &Arc<Self>, body: http_kit::Body) -> http_kit::Body {
        use axum::body::HttpBody;
        use http_body_util::BodyExt;
        use http_kit::{Body, BodyError, ReceiveError};

        if body.is_end_stream() {
            return body;
        }
        let activity = self.clone();
        Body::new(body.map_err(move |error| {
            // Only Kit's body decoder can tell if a FIN truncated the upload.
            if matches!(
                error,
                BodyError::Receive(ReceiveError::Incomplete | ReceiveError::Connection(_))
            ) {
                activity.upload_failed.store(true, Ordering::Relaxed);
                activity.changed.notify_one();
            }
            error
        }))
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
}

impl<R: Read> Reader<R> {
    pub(super) fn new(read: R, pending: Bytes, activity: Arc<Activity>) -> Self {
        Self {
            inner: Rc::new(Mutex::new(prefetched::Reader::new(pending, read))),
            activity,
        }
    }

    pub(super) fn for_driver(&self) -> Self {
        Self {
            inner: self.inner.clone(),
            activity: self.activity.clone(),
        }
    }

    pub(super) async fn closed(&self) -> io::Result<()> {
        let activity = &self.activity;
        let mut eof = false;
        loop {
            if activity.upload_failed.load(Ordering::Relaxed) {
                return Ok(());
            }
            if eof || !activity.is_responding() {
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
            // A clean EOF closes the read side only. The driver can still
            // answer accepted requests or confirm a truncated upload.
            eof = n == 0;
        }
    }
}

impl<R: Read> Read for Reader<R> {
    async fn read<B: IoBufMut>(&mut self, buf: B) -> BufResult<usize, B> {
        self.activity.changed.notify_one();
        self.inner.lock().await.read(buf).await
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
        self.inner.try_lock().is_ok_and(|read| read.can_splice())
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
