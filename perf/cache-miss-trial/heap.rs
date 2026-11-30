#[cfg(test)]
mod retained_key_probe {
    use super::*;
    use std::alloc::{GlobalAlloc, Layout, System};
    use std::sync::atomic::{AtomicIsize, Ordering::Relaxed};

    struct Counted;
    static LIVE: AtomicIsize = AtomicIsize::new(0);

    #[global_allocator]
    static ALLOC: Counted = Counted;

    // Forward the original layout and pointer to System. The counter uses no heap memory.
    unsafe impl GlobalAlloc for Counted {
        unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
            let ptr = unsafe { System.alloc(layout) };
            if !ptr.is_null() {
                LIVE.fetch_add(layout.size() as isize, Relaxed);
            }
            ptr
        }
        unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
            LIVE.fetch_sub(layout.size() as isize, Relaxed);
            unsafe { System.dealloc(ptr, layout) };
        }
    }

    #[test]
    fn pending_heap() {
        let policies = Policies::from_env().unwrap();
        let requests: Vec<_> = (0..64)
            .map(|item| {
                Request::builder()
                    .uri(format!("/api/item/{item}"))
                    .header("Host", "127.0.0.1:12345")
                    .header("Accept", "*/*")
                    .header("Accept-Encoding", "gzip, deflate, br")
                    .header("User-Agent", "Python/3.14 aiohttp/3.14.5")
                    .body(Body::empty())
                    .unwrap()
            })
            .collect();
        let mut pending = Vec::with_capacity(requests.len());
        let before = LIVE.load(Relaxed);
        for req in &requests {
            pending.push(policies.cache_lookup(req));
        }
        let retained = LIVE.load(Relaxed) - before;
        let tracked = pending
            .iter()
            .filter(|v| matches!(v, Lookup::Miss(Some(_))))
            .count();
        println!("retained={retained} tracked={tracked}");
        std::hint::black_box(&pending);
    }
}
