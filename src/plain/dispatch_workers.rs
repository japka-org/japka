//! Distribute HTTP/1 connections across local executors on the shared runtime.
use std::io;
use tokio::{runtime::Handle, sync::mpsc, task::LocalSet};

pub(crate) struct ConnectionWorkers<T, F> {
    senders: Vec<mpsc::Sender<T>>,
    spawn: F,
    next: usize,
}

impl<T, F> ConnectionWorkers<T, F>
where
    T: Send + 'static,
    F: Fn(T) + Clone + Send + 'static,
{
    pub(crate) fn new(spawn: F) -> io::Result<Self> {
        let runtime = Handle::current();
        let workers = runtime.metrics().num_workers();
        let mut senders = Vec::with_capacity(workers - 1);
        for index in 1..workers {
            let (sender, mut incoming) = mpsc::channel(64);
            let runtime = runtime.clone();
            let spawn = spawn.clone();
            // Owned-I/O futures are local. The executors share Tokio's reactor
            // and bounded blocking pool.
            std::thread::Builder::new()
                .name(format!("japka-h1-{index}"))
                .spawn(move || {
                    runtime.block_on(LocalSet::new().run_until(async move {
                        while let Some(item) = incoming.recv().await {
                            spawn(item);
                        }
                    }));
                })?;
            senders.push(sender);
        }
        Ok(Self {
            senders,
            spawn,
            next: 0,
        })
    }

    /// Run the spawn callback on the selected worker or on the caller's local executor.
    pub(crate) fn dispatch(&mut self, mut item: T) -> io::Result<()> {
        if self.next < self.senders.len() {
            for offset in 0..self.senders.len() {
                let target = (self.next + offset) % self.senders.len();
                match self.senders[target].try_send(item) {
                    Ok(()) => {
                        self.next = target + 1;
                        return Ok(());
                    }
                    Err(mpsc::error::TrySendError::Full(returned)) => item = returned,
                    Err(mpsc::error::TrySendError::Closed(_)) => {
                        return Err(io::Error::other("HTTP/1 worker stopped"));
                    }
                }
            }
        }
        (self.spawn)(item);
        self.next = 0;
        Ok(())
    }
}
