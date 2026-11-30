---
name: japka-feature
description: Use when developing or reviewing an operator-visible Japka feature, from the request or CLI invocation through live acceptance checks and operator documentation.
---

Start with the relevant [operator guide](../../../docs/README.md). Describe one successful request or command and a failure that matters to the operator. State the observable result, such as the response body and status, diagnostic, or configuration that continues serving traffic.

Find the closest existing check in the [feature CI workflow](../../../.github/workflows/features.yml). Extend it when the contract changes. Use a Rust unit test for an isolated state transition. For behavior involving listeners, backends, files or configuration, exercise the built binary. For a bug fix, run the regression against the affected revision first and confirm it fails at the expected assertion.

- For proxy changes, assert both the client response and what reached the upstream. For overlapping requests, coordinate their order with bounded events.
- For reload changes, keep traffic active during publication and verify that a rejected candidate leaves the working configuration in service.
- Reuse the loopback fixtures in `checks/`, temporary directories and dynamically assigned ports. Build with `cargo build --locked` and run the selected check with the arguments used in CI. For Linux HTTPS sendfile, the [native kTLS check](../../../docs/static-io.md#linux-sendfile) verifies the syscall on an eligible host.

Update the owning guide when behavior changes. Include a runnable example for a new operator action. For JSON configuration changes, verify the published schema and CLI output with `python3 checks/config_review.py`.

For published guide edits, run `npm ci` in `website/` if dependencies are missing, then `npm run build && npm run check:links` there to verify the rendered pages and links.
