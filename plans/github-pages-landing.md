# Japka project website plan

Build a documentation-first project site with a custom Astro homepage and Starlight guides. Use GitHub Pages as the public address. For the current repository, the proposed share URL is `https://japka-rs.github.io/japka/`, assuming the default project domain. The same source can build under a Read the Docs version path if maintainers later want release-specific manuals. [GitHub Pages project URLs](https://docs.github.com/en/pages/getting-started-with-github-pages/what-is-github-pages) · [Read the Docs guide for Starlight](https://docs.readthedocs.com/platform/stable/intro/starlight.html)

## What a visitor sees

A developer opening the link from a social feed should be able to explain where Japka fits in their stack, try one request, and find the guide for their own setup.

| Page area | Proposed content and action |
| --- | --- |
| Header | Japka wordmark, Documentation, GitHub. Keep both links visible on a phone. |
| Hero | **A Rust web server, reverse proxy, and load balancer.** Follow with “Serve your site from disk and send requests under `/api/` to your application.” Primary action **Serve your first page** opens the Cargo sample. Secondary action **Browse the docs** opens the guide index. |
| Request diagram | Beside the headline, show two requests entering Japka. Trace `GET /` to `public/index.html` and `GET /api/items` to a pool with two application backends. Label it “Example routing” and link the caption to the routing guide. On mobile, stack the two paths below the actions. |
| Try Japka | Cargo and Docker tabs show a short, copyable example from the deployment guide. The Cargo sample creates a public directory containing “Hello from Japka”. The Docker sample serves the bundled “Japka is running” page. Show the second-terminal curl request and its expected result for the selected tab. Link Kubernetes users directly to the manifest walkthrough. |
| Operator guides | Use a compact list of tasks with a sentence each. Lead with **Route and balance requests**, **Review a configuration change**, **Enable HTTPS**, and **Migrate from NGINX**. The review entry shows the actual `japka config plan active.json candidate.json --json` command and links to the worked example. |
| Project details | Link to releases, crates.io, the MIT license, and benchmarks. Label the benchmark link “Throughput, p95 latency, and test setup” so readers can judge results against their own workloads. |

### Example routing

```mermaid
flowchart TD
    accTitle: Japka routes two example HTTP requests
    accDescr: A home page request reads a file. An API request goes to one of two application backends.
    client[Browser] --> japka[Japka]
    japka -->|GET /| disk["public/index.html"]
    japka -->|GET /api/items| pool[Choose a healthy backend]
    pool --> api1[App A]
    pool --> api2[App B]
```

In this example, Japka reads the homepage from disk and sends each API request to one healthy application instance. Use the diagram and caption together on the homepage and in the routing guide.

### Visual and component decisions

Use the existing pliers mark, forest green, orange handle, and warm off-white from [Japka’s brand assets](../public/brand/). Give the request diagram the visual weight of an illustration, with a green line for static files and an orange fork for the backend pool. Label both paths in text. Carry the same fork into the social card so the preview and destination are recognizable together.

Use Geist for headings and body, and IBM Plex Mono for paths, commands, and responses. Start at 16px body size, keep prose near 70 characters per line, and allow command blocks to scroll independently on phones. Use green for the primary action, orange sparingly for routing details, and an explicit focus ring in both light and dark themes.

At implementation, select a neutral preset in shadcn/ui Create, record its generated preset in the site setup, and map its semantic color tokens to Japka’s palette. Add its **Button** styling to real CTA links and its **Tabs** component to the install example. Give the copy button a text label and announce success. Use semantic HTML for the navigation and guide list. Hydrate the interactive example only, with the full installation guide reachable in the initial HTML. Scope landing styles so code blocks, tables, search, and sidebar navigation retain Starlight’s documentation styling. [shadcn/ui Create](https://ui.shadcn.com/create) · [Official Astro integration](https://ui.shadcn.com/docs/installation/astro)

### Project sites informing the design

- **Caddy** puts the docs and a working demonstration in its opening screen. Borrow that proximity. Japka’s demonstration should let a visitor follow one request from the listener to its destination. [Caddy](https://caddyserver.com/)
- **FrankenPHP** puts native and Docker commands behind a small selector near the top. Use that pattern for Japka and add the response to look for, so readers can tell when their first request succeeded. [FrankenPHP](https://frankenphp.dev/)

## Publishing the existing documentation

Keep the frontend in `website/` with its own package manifest and lockfile. The existing [bundled sample page](../public/index.html) is part of the server’s first-run experience. Import its brand assets explicitly into the website build. Use `website/src/pages/index.astro` for the homepage and Starlight for the following routes, relative to the host’s configured base.

| Published route | Repository source | Role |
| --- | --- | --- |
| `docs/` | [Documentation home](../docs/README.md) | Entry by deployment method, including the AI setup prompt |
| `docs/deployment/` | [Deployment](../docs/deployment.md) | Cargo, Docker, and Kubernetes instructions |
| `docs/routing/`, `docs/edge/` | [Routing](../docs/routing.md), [edge protocols](../docs/edge.md) | Hostnames, paths, health checks, and TLS |
| `docs/config-review/`, `docs/reload/` | [Config review](../docs/config-review.md), [reloads](../docs/reload.md) | Validate, review, apply, and verify changes |
| `docs/migration/` | [NGINX migration](../docs/migration.md) | Assess and test a migration |
| `docs/policy/`, `docs/static-io/`, `docs/streams/`, `docs/performance/` | [Policy](../docs/policy.md), [static I/O](../docs/static-io.md), [streams](../docs/streams.md), [performance](../docs/performance.md) | Reference and measurement |

Generate Starlight collection entries at build time from these Markdown files. Map each first heading to its page title, render it once, and preserve section anchors such as `#install-with-cargo`. Resolve relative Markdown links against their original file, then map them to published routes. Copy linked benchmark CSVs and the CLI report schema as downloadable assets. Resolve repository-only links such as `../deploy/kubernetes.yaml` and `../perf/run.py` to the corresponding file at the build revision on GitHub. Keep edits in the original guides so GitHub readers and both site builds receive the same corrections.

## Authoring diagrams and guides on GitHub

Keep the canonical diagrams in fenced `mermaid` blocks in the routing and config review guides. During the website build, render those blocks to accessible SVGs and reuse the routing figure on the homepage. Give each figure a short caption, accessible title, and description. Pin the renderer, fail the build on invalid diagrams, and size the diagrams for a single column on mobile. GitHub can render the source blocks directly in a pull request’s rendered Markdown view. [GitHub diagrams](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/creating-diagrams) · [Mermaid CLI](https://github.com/mermaid-js/mermaid-cli) · [Mermaid accessibility](https://mermaid.js.org/config/accessibility.html)

<details>
<summary>Proposed diagram for the Unix configuration review guide</summary>

```mermaid
sequenceDiagram
    accTitle: Review and apply a Japka configuration
    accDescr: The deploy job verifies the reviewed change, reloads it, and restores the previous file if the route probe fails.
    participant R as Reviewer
    participant D as Deploy job
    participant J as Japka
    R->>D: Approve saved plan digest
    D->>D: Verify plan, candidate, and running baseline
    D->>J: Apply reviewed file and signal reload
    J-->>D: Acknowledge candidate digest
    D->>J: Probe affected route
    alt Expected response
        D-->>R: Report success
    else Probe fails
        D->>J: Restore previous file and reload
        J-->>D: Acknowledge restored digest
        D-->>R: Report failed probe and rollback
    end
```

</details>

> [!IMPORTANT]
> The reader needs to see the approval and rollback conditions before applying a change. Keep those conditions in visible prose. Use collapsible sections for supporting material such as a full sample plan.

Enable GitHub Flavored Markdown tables and task lists in the website build. Translate GitHub alert markers into titled Starlight asides, retain native `<details>` and `<summary>`, and preserve language labels on shell and JSON examples. Use tables for configuration fields, heading links for specific procedures, and checklists for verification. Keep these constructs in plain Markdown so contributors can review the same source on GitHub. [GitHub Markdown syntax](https://docs.github.com/en/get-started/writing-on-github/getting-started-with-writing-and-formatting-on-github/basic-writing-and-formatting-syntax)

Verify the Markdown integration on GitHub and in each hosting build:

- [ ] Each Mermaid block displays a figure with legible labels. The published figure and caption are available with JavaScript disabled.
- [ ] The important alert has a visible title, and the optional example expands by keyboard.
- [ ] Tables preserve header cells, task lists retain their state, and code samples preserve line breaks for copying.
- [ ] A relative link with a heading fragment reaches the same section when opened on GitHub, Pages, or a versioned docs build.

## Sharing the link

Use **Japka — Rust web server, reverse proxy, and load balancer** as the homepage title. Pair it with the description “Serve static sites, route API requests, and balance traffic across backends. Try Japka with Cargo or Docker and explore the operator guides.”

Generate a 1200 × 630 PNG with the pliers mark, project name, and the two request paths. Keep the name and descriptor inside the central area and check legibility at feed thumbnail size. Render the title, description, canonical link, Open Graph type, URL, title, description, image, dimensions, and image alt text in the initial HTML. Add `twitter:card=summary_large_image`. Use absolute HTTPS URLs for the image and canonical link. Give each guide its own title, description, and share URL so sharing the migration guide opens that guide directly. [Open Graph protocol](https://ogp.me/)

## Implementation and acceptance

1. **Prove the docs build.** Scaffold Astro, Starlight, and the shadcn/ui Astro integration in `website/`. First render the docs index, deployment guide, and performance page. Follow a deep link, a Kubernetes manifest link, and a benchmark download. Then import the remaining guides and enable Starlight search.
2. **Build the landing page and share card.** Implement the proposed desktop and mobile layouts. Compare the Cargo and Docker examples with the deployment guide, including prerequisites, the working directory, and expected responses. Test keyboard tab selection, copy feedback, focus visibility, contrast, and the 360px layout. With JavaScript disabled, verify that the description, routing example, and links into the guides are visible.
3. **Exercise both hosting paths.** For Pages, set Astro’s site origin to `https://japka-rs.github.io` and base to `/japka/`. Add a root `.readthedocs.yaml` v2 build using the same locked install and build in `website/`. On Read the Docs, derive the origin and base from `READTHEDOCS_CANONICAL_URL` and copy the contents of `website/dist/` into `$READTHEDOCS_OUTPUT/html/`. In CI, serve builds under both `/japka/` and a representative `/en/latest/` prefix. Crawl links, anchors, search assets, favicon, and social image from a nested guide. A build under the second prefix establishes portability before connecting a Read the Docs project. [Astro on GitHub Pages](https://docs.astro.build/en/guides/deploy/github/) · [Read the Docs build and base path](https://docs.readthedocs.com/platform/stable/intro/starlight.html)
4. **Publish and verify.** Build on pull requests. On a successful build from `main`, deploy the static artifact through GitHub Actions to the `github-pages` environment. Select GitHub Actions as the repository’s Pages source. Fetch the public homepage and a deep-linked guide, confirm HTTP 200 and the expected headings, and inspect the returned share metadata and image with a social preview inspector. Once those checks pass, add the verified homepage URL to the repository About field and README.
