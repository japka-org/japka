import { defineConfig } from "astro/config";
import react from "@astrojs/react";
import starlight from "@astrojs/starlight";
import tailwind from "@tailwindcss/vite";
import { prepareSite } from "./scripts/prepare.mjs";
import {
  address,
  base,
  guidePath,
  guides,
  imageAlt,
  repository,
} from "./scripts/project.mjs";

const items = guides.map(([slug, label]) => ({
  slug: guidePath(slug).replace(/\/$/, ""),
  label,
}));
export default defineConfig({
  site: address.origin,
  base,
  trailingSlash: "always",
  vite: { plugins: [tailwind()] },
  integrations: [
    {
      name: "japka-guides",
      hooks: {
        "astro:config:setup": async ({ addWatchFile }) => {
          addWatchFile(new URL("../AGENTS.md", import.meta.url));
          for (const [name] of guides)
            addWatchFile(new URL(`../docs/${name}.md`, import.meta.url));
          addWatchFile(new URL("../docs/config.schema.json", import.meta.url));
          await prepareSite();
        },
      },
    },
    react(),
    starlight({
      title: "Japka",
      components: { PageTitle: "./src/components/GuideTitle.astro" },
      favicon: "/generated/favicon.png",
      logo: { src: "../public/brand/japka-icon.png", alt: "" },
      social: [{ icon: "github", label: "GitHub", href: repository }],
      customCss: ["./src/styles/guides.css"],
      head: [
        {
          tag: "link",
          attrs: {
            rel: "describedby",
            type: "text/plain",
            title: "Agent documentation index",
            href: base + "llms.txt",
          },
        },
        {
          tag: "meta",
          attrs: {
            property: "og:image",
            content: new URL(base + "generated/social.png", address).href,
          },
        },
        { tag: "meta", attrs: { property: "og:image:alt", content: imageAlt } },
        ...[
          ["width", "1200"],
          ["height", "630"],
        ].map(([key, content]) => ({
          tag: "meta",
          attrs: { property: "og:image:" + key, content },
        })),
      ],
      sidebar: [
        { label: "Get started", items: items.slice(0, 2) },
        { label: "Operate Japka", items: items.slice(2, 7) },
        { label: "Reference", items: items.slice(7) },
      ],
    }),
  ],
});
