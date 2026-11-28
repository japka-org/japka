# Japka project site

From this directory, use Node 24, run `npm ci`, and start `npm run dev`. The default site URL is [japka.org](https://japka.org/), with guides under [/docs/](https://japka.org/docs/). Run `npm run build` and `npm run check:links` to build the static artifact and check its routes, anchors, search assets, and share metadata. The check uses Python 3.

Edit operator content in [the repository guides](../docs/). The Astro build prepares Starlight pages, resolves repository links at the build revision, renders Mermaid diagrams, and generates the social card. Add new guides to `scripts/project.mjs`. The homepage uses the neutral New York shadcn/ui Button and Tabs components, Geist, Instrument Serif, and IBM Plex Mono.

The [Pages workflow](../.github/workflows/website.yml) checks both hosting prefixes and publishes successful builds from main. Choose **GitHub Actions** as the repository's Pages source. The [Read the Docs configuration](../.readthedocs.yaml) builds the same site at the version URL supplied by the host. To preview a custom domain or prefix locally, set `JAPKA_SITE_URL` to its full URL for the build and link check.
