#!/usr/bin/env node
// Writes the playground as a folder another site can serve and show in an
// iframe (docs/dev/playground_embed.md). The page loads nothing from any other
// origin: CodeMirror is copied in (checked against its integrity hash), and
// runtime.json names the Pyodide folder and wheels the site serves itself.
//
//   node website/scripts/build-embed.mjs <folder>
import { createHash } from "node:crypto";
import {
  cpSync,
  existsSync,
  mkdirSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { basename, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  contentSecurityPolicy,
  scripts,
  stylesheets,
} from "../src/lib/playground-assets.mjs";
import { playgroundMarkup } from "../src/lib/playground-page.mjs";

const SITE = "https://seqeralabs.github.io/nf-metro/latest/";
const PLAYGROUND = fileURLToPath(
  new URL("../public/playground/", import.meta.url),
);
const OWN = ["app.js", "embed.js", "style.css", "embed.css", "worker.js"];

async function vendor(url, integrity, folder) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url}: ${response.status}`);
  const data = Buffer.from(await response.arrayBuffer());
  const [algorithm, expected] = integrity.split(/-(.*)/s);
  const got = createHash(algorithm).update(data).digest("base64");
  if (got !== expected) throw new Error(`${url}: integrity mismatch`);
  const name = basename(new URL(url).pathname);
  writeFileSync(join(folder, "vendor", name), data);
  return `vendor/${name}`;
}

export default async function buildEmbed(folder) {
  rmSync(join(folder, "vendor"), { recursive: true, force: true });
  mkdirSync(join(folder, "vendor"), { recursive: true });
  const css = await Promise.all(
    stylesheets.map(({ href, integrity }) => vendor(href, integrity, folder)),
  );
  const js = await Promise.all(
    scripts.map(({ src, integrity }) => vendor(src, integrity, folder)),
  );
  for (const name of OWN) cpSync(join(PLAYGROUND, name), join(folder, name));
  const markup = playgroundMarkup((path) => `${SITE}${path}`);
  const policy = contentSecurityPolicy([], { selfContained: true });
  const link = (href) => `    <link rel="stylesheet" href="${href}" />`;
  const script = (src) => `    <script src="${src}"></script>`;
  // host.css comes last: it is the embedding site's own, for its colours.
  writeFileSync(
    join(folder, "index.html"),
    `<!doctype html>
<html lang="en" data-nfm-embed>
  <head>
    <meta charset="utf-8" />
    <meta http-equiv="Content-Security-Policy" content="${policy}" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Metro map editor</title>
${[...css, "style.css", "embed.css", "host.css"].map(link).join("\n")}
  </head>
  <body>
${markup}
${[...js, "app.js", "embed.js"].map(script).join("\n")}
  </body>
</html>
`,
  );
}

// Compared as real paths: Node follows symlinks to a module, not in argv.
const isRun =
  process.argv[1] &&
  existsSync(process.argv[1]) &&
  realpathSync(process.argv[1]) ===
    realpathSync(fileURLToPath(import.meta.url));

if (isRun) {
  const folder = process.argv[2];
  if (!folder) {
    console.error("usage: build-embed.mjs <folder>");
    process.exit(1);
  }
  mkdirSync(folder, { recursive: true });
  await buildEmbed(resolve(folder));
}
