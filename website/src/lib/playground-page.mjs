// The playground's markup as plain HTML, read from the Astro page, for the
// pages that run it outside the docs site: the e2e harness and the embeddable
// page.
import { readFileSync } from "node:fs";

// `link` turns a path under the site's base ("playground/app.js", "guide/")
// into the href the page needs.
export function playgroundMarkup(link) {
  const page = readFileSync(
    new URL("../pages/playground.astro", import.meta.url),
    "utf8",
  );
  const match = page.match(
    /<!-- playground:begin -->([\s\S]*?)<!-- playground:end -->/,
  );
  if (!match) throw new Error("playground.astro lacks the playground markers");
  const markup = match[1].replace(/\{`\$\{base\}([^`]*)`\}/g, (_, path) =>
    JSON.stringify(link(path)),
  );
  const leftover = markup.match(/=\{[^}]*\}/);
  if (leftover)
    throw new Error(`Unsupported template expression: ${leftover[0]}`);
  return markup;
}
