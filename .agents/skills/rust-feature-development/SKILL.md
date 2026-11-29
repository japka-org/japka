---
name: rust-feature-development
description: Use when implementing or reviewing Rust changes in Japka, especially request dispatch, static responses, backend connections, performance work, or dead-code removal.
---

Trace the affected path from the listener to the code that owns the behavior. The [request map](../../../tools/README.md) shows where HTTP/1, HTTP/2 and HTTP/3 diverge and rejoin. Before deleting a symbol that appears unused, check Rust references, platform-specific builds and the relevant entry points. Gortex can help locate callers.

Keep route selection in `src/routing.rs` and backend connection handling in `src/upstream.rs`. For static responses, reuse `StaticConditions` in `src/static_io/response.rs` so cached and streamed files agree on validators. Check existing helpers and the pinned dependency APIs before adding a wrapper.

For a performance change, identify the repeated work on the measured path. Check whether a clone or allocation needs to cross a task or ownership boundary. Compare release builds with the same [workload](../../../docs/performance.md#run-the-end-to-end-suite) and inputs. Distinguish retained heap, process memory and request timings. When publishing results, record both revisions or the trial patch and link the command and any probe needed to reproduce the numbers.

Run the Rust checks from the checkout root, then use the [feature skill](../japka-feature/SKILL.md) for changes visible outside the process.

```sh
cargo fmt --check
cargo clippy --all-targets --locked -- -D warnings
cargo test --locked
cargo build --locked
```

The Goose client has its own manifest. For Rust edits under `perf/`, run `cargo fmt --manifest-path perf/Cargo.toml --check` and `cargo build --manifest-path perf/Cargo.toml --release --locked`.
