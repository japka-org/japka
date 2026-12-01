---
name: security-audit
description: Review Japka security controls from source, independently verify candidate findings, and record evidence and remediation. Use for a defensive security review of a Japka revision.
---

# Japka security audit

This repository adapts the source-review and independent-verification stages of Cloudflare’s security audit skill. The findings schema and both validators are upstream files distributed under the accompanying MIT license. [Pinned upstream revision](https://github.com/cloudflare/security-audit-skill/tree/c1c8a8c1471069fb0e188eeaff69b8e8db6564a8/skills/security-audit)

1. Record the commit, scope, model, and prior evidence. Map the boundaries between clients, the proxy, upstreams, local files, and release credentials as applicable.
2. Inspect tracked source and configuration read-only. Trace each security control from the production entry point through its callers, defaults, fallbacks, and existing tests. Report security impact, exact source locations, and the narrowest defensive fix. Use static evidence throughout. Keep execution, probes, reproductions, and exploit development outside this profile.
3. Collect each researcher’s initial report independently. Have a second reader inspect candidates against the same revision and look for counterevidence. List the paths each researcher reviewed and the gaps that remain.
4. Use Cloudflare’s verdicts. A candidate established only by static review stays `needs_validation` when the observed result required for `confirmed` is missing. Record the precise missing evidence without assigning severity. Use `rejected` when the current source disproves a claim. Keep hardening suggestions separate.
5. Save the coverage summary and findings outside the checkout in a private directory. Record the reviewed controls, source checks, and unresolved questions in upstream coverage-ledger format. Validate both files before delivering the report.

```sh
node .agents/skills/security-audit/validate-coverage-ledger.cjs "$audit_dir/coverage-ledger.json"
node .agents/skills/security-audit/validate-findings.cjs "$audit_dir/findings.json"
```

Herdr Core users can run the two security researcher templates from this checkout. [Role setup and invocation](../../../tools/README.md#security-researchers)
