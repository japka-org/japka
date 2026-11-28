import { execFileSync } from "node:child_process";
import {
  copyFile,
  mkdir,
  readFile,
  readdir,
  rm,
  writeFile,
} from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import sharp from "sharp";
import { renderMermaidSVG } from "beautiful-mermaid";
import { base, guidePath, guides, repository } from "./project.mjs";

const root = fileURLToPath(new URL("../../", import.meta.url));
const docs = path.join(root, "docs");
const collection = path.join(root, "website/src/content/docs/docs");
const assets = path.join(root, "website/public/generated");
const revision =
  process.env.GITHUB_SHA ||
  process.env.READTHEDOCS_GIT_COMMIT_HASH ||
  execFileSync("git", ["rev-parse", "HEAD"], {
    cwd: root,
    encoding: "utf8",
  }).trim();

function diagram(source) {
  const title = source.match(/^\s*accTitle:\s*(.+)$/m)?.[1];
  const description = source.match(/^\s*accDescr:\s*(.+)$/m)?.[1];
  if (!title || !description)
    throw new Error("Add accTitle and accDescr to each Mermaid figure.");
  const chart = source.replace(/^\s*acc(?:Title|Descr):.*$/gm, "");
  const svg = renderMermaidSVG(chart, {
    bg: "#073d32",
    fg: "#fff8e7",
    line: "#9fc8a8",
    accent: "#fa996a",
    surface: "#164c3c",
    border: "#9ac0a2",
    muted: "#fff2da",
    font: "monospace",
    padding: 18,
    nodeSpacing: 24,
    layerSpacing: 22,
    transparent: true,
  }).replace(/^\s*@import url\(.*?\);/gm, "");
  const escape = (value) =>
    value
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  const accessible = svg.replace(
    /<svg([^>]*)>/,
    (_, attributes) =>
      `<svg${attributes} role="img" aria-labelledby="figure-title figure-desc"><title id="figure-title">${escape(title)}</title><desc id="figure-desc">${escape(description)}</desc>`,
  );
  return { svg: accessible, description };
}

function target(url) {
  if (/^(?:[a-z]+:|#|\/)/i.test(url)) return url;
  const [file, fragment] = url.split("#");
  if (file.startsWith("../"))
    return `${repository}/blob/${revision}/${file.slice(3)}${fragment ? "#" + fragment : ""}`;
  if (file.endsWith(".md"))
    return (
      base + guidePath(file.slice(0, -3)) + (fragment ? "#" + fragment : "")
    );
  return base + "generated/" + file;
}

async function makeBrandAssets() {
  // Remove the cream paper behind the two-color wordmark so it sits on either theme.
  const { data, info } = await sharp(
    path.join(root, "public/brand/japka-logo.png"),
  )
    .resize(520)
    .ensureAlpha()
    .raw()
    .toBuffer({ resolveWithObject: true });
  for (let i = 0; i < data.length; i += 4) {
    const opacity = Math.min(1, Math.max(0, (230 - data[i + 1]) / 120));
    data[i + 3] = Math.round(255 * opacity);
  }
  const mark = sharp(data, {
    raw: { width: info.width, height: info.height, channels: 4 },
  });
  await mark
    .clone()
    .resize(256)
    .webp()
    .toFile(path.join(assets, "wordmark.webp"));
  const art = `<svg width="1200" height="630" xmlns="http://www.w3.org/2000/svg">
    <rect width="1200" height="630" fill="#f6efdf"/>
    <g fill="none" stroke-width="5"><path d="M620 300H740Q760 300 760 280V180H1120" stroke="#25604a"/><path d="M740 300Q760 300 760 320V400H1120" stroke="#cc5423"/></g>
    <g font-family="monospace" font-size="29" fill="#073d32"><text x="820" y="160">GET /</text><text x="820" y="380">GET /api/items</text></g>
    <g fill="#123e31" font-family="sans-serif" font-weight="bold" font-size="58"><text x="76" y="407">Rust web server</text><text x="76" y="477">&amp; reverse proxy</text></g>
  </svg>`;
  const logo = await mark.png().toBuffer();
  await sharp(Buffer.from(art))
    .composite([{ input: logo, left: 60, top: 100 }])
    .png()
    .toFile(path.join(assets, "social.png"));
}

export async function prepareSite() {
  await Promise.all([
    mkdir(collection, { recursive: true }),
    mkdir(assets, { recursive: true }),
  ]);
  const expected = new Set();
  for (const [name, , description] of guides) {
    const source = await readFile(path.join(docs, name + ".md"), "utf8");
    const [, title, body] = source.match(/^# (.+)\n+([\s\S]*)$/);
    const parts = body.split(/(^```[^\n]*\n[\s\S]*?^```[ \t]*$)/gm);
    let count = 0;
    for (const [index, part] of parts.entries()) {
      if (part.startsWith("```mermaid\n")) {
        const { svg, description: alt } = diagram(part.slice(11, -3));
        const filename = `${name}-${++count}.svg`;
        await writeFile(path.join(assets, filename), svg);
        parts[index] = `![${alt}](${base}generated/${filename})`;
      } else if (!part.startsWith("```")) {
        parts[index] = part
          .replace(/\]\(([^)\s]+)\)/g, (_, url) => `](${target(url)})`)
          .replace(
            /^> \[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\n((?:^>.*(?:\n|$))+)/gm,
            (_, kind, lines) => {
              const type =
                { IMPORTANT: "note", WARNING: "caution", CAUTION: "danger" }[
                  kind
                ] || kind.toLowerCase();
              return `:::${type}[${kind[0] + kind.slice(1).toLowerCase()}]\n${lines.replace(/^> ?/gm, "").trimEnd()}\n:::\n`;
            },
          );
      }
    }
    const file = (name === "README" ? "index" : name) + ".md";
    expected.add(file);
    await writeFile(
      path.join(collection, file),
      `---\ntitle: ${JSON.stringify(title)}\ndescription: ${JSON.stringify(description)}\n---\n\n${parts.join("")}`,
    );
  }
  for (const file of await readdir(collection)) {
    if (file.endsWith(".md") && !expected.has(file))
      await rm(path.join(collection, file));
  }
  for (const file of await readdir(docs)) {
    if (/\.(csv|json)$/.test(file))
      await copyFile(path.join(docs, file), path.join(assets, file));
  }
  await copyFile(
    path.join(root, "public/brand/favicon.png"),
    path.join(assets, "favicon.png"),
  );
  await makeBrandAssets();
}
