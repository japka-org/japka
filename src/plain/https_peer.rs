//! Observe peer closure while the HTTP/1 writer waits on a response body.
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
    changed: Notify,
}

impl Activity {
    pub(super) fn begin(self: &Arc<Self>) -> ResponseGuard {
        self.responding.store(true, Ordering::Relaxed);
        self.changed.notify_one();
        ResponseGuard(self.clone())
    }

    fn is_responding(&self) -> bool {
        self.responding.load(Ordering::Relaxed)
    }
}

pub(super) struct ResponseGuard(Arc<Activity>);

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
    pub(super) fn new(read: R, activity: Arc<Activity>) -> Self {
        Self {
            inner: Rc::new(Mutex::new(prefetched::Reader::new(Bytes::new(), read))),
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
        loop {
            if !activity.is_responding() {
                activity.changed.notified().await;
                continue;
            }
            let mut read = self.inner.lock().await;
            let remaining = MAX_PREFETCH - read.pending_len();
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
                // The HTTP driver may already hold a pipelined request. Stop
                // probing and let the driver finish before it sees the EOF.
                drop(read);
                return std::future::pending().await;
            }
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
