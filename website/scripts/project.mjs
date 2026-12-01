export const repository = "https://github.com/japka-org/japka";
export const address = new URL(
  process.env.READTHEDOCS_CANONICAL_URL ||
    process.env.JAPKA_SITE_URL ||
    "https://japka.org/",
);
export const base = address.pathname.replace(/\/?$/, "/");
export const imageAlt =
  "Japka web server and reverse proxy, with routes for static files and API requests.";

export const guides = [
  [
    "README",
    "Documentation",
    "Choose a deployment method and find the right operator guide.",
  ],
  [
    "deployment",
    "Installation",
    "Install with Cargo, run the container, or deploy Japka to Kubernetes.",
  ],
  [
    "routing",
    "Routing and load balancing",
    "Route by host and path, balance requests, and check backend health.",
  ],
  [
    "config-review",
    "Configuration review",
    "Compare a candidate with japka config plan and verify the approved deployment.",
  ],
  [
    "reload",
    "Graceful reloads",
    "Apply updated routes and certificates while active requests finish.",
  ],
  [
    "edge",
    "HTTPS and HTTP/3",
    "Configure certificates, HTTP/2, QUIC, and plaintext redirects.",
  ],
  [
    "migration",
    "NGINX migration",
    "Translate an NGINX configuration and compare responses before switching traffic.",
  ],
  [
    "policy",
    "HTTP policies",
    "Configure access rules, rate limits, compression, and access logging.",
  ],
  [
    "static-io",
    "Static files",
    "Set document roots, direct file transfers, and the immutable asset cache.",
  ],
  [
    "streams",
    "TCP and UDP",
    "Configure transport listeners and backend pools for TCP, UDP, and mail.",
  ],
  [
    "performance",
    "Benchmarks",
    "Explore throughput, p95 latency, and the setup for reproducing each workload.",
  ],
  [
    "releases",
    "Release Japka",
    "Verify a candidate and publish its native archives, container images and Cargo crate.",
  ],
];

export function guidePath(name) {
  return name === "README" ? "docs/" : `docs/${name}/`;
}

export function localizeAgentLinks(text) {
  return text.replace(
    /https:\/\/japka\.org\/(AGENTS\.md|llms\.txt)/g,
    (_, file) => new URL(base + file, address).href,
  );
}

export function markdownPath(name) {
  return "docs/" + (name === "README" ? "index" : name) + ".md";
}
