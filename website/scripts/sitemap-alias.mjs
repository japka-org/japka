import { copyFile } from "node:fs/promises";

// Keep the conventional URL in robots.txt in sync with Astro’s sitemap index.
await copyFile("dist/sitemap-index.xml", "dist/sitemap.xml");
