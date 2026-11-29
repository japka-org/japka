//! Keep the HTTP/1 header deadline running when the first byte arrives.
use http_kit_io::{Timer, tokio::Tokio};
use std::{cell::Cell, future::Future, time::Instant};

#[derive(Default)]
pub(super) struct HeaderTimer(Cell<Option<Instant>>);

impl HeaderTimer {
    pub(super) fn reset(&self) {
        self.0.set(None);
    }
}

impl Timer for &HeaderTimer {
    fn sleep_until(&self, deadline: Instant) -> impl Future<Output = ()> {
        let deadline = self
            .0
            .get()
            .map_or(deadline, |initial| initial.min(deadline));
        self.0.set(Some(deadline));
        Tokio.sleep_until(deadline)
    }
}
