// Loads the built playground page (website/dist, from `npm run build` with
// the default base) under its /nf-metro/ base path and fails on any Content
// Security Policy violation. The e2e harness runs under the same policy but
// without Starlight's inline scripts, whose hashes only the built page has.
//
//   cd website && npm run build && node playground-tests/check-built-page.mjs
import { createReadStream, existsSync, statSync } from "node:fs";
import { createServer } from "node:http";
import { extname, join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";

const DIST = fileURLToPath(new URL("../dist/", import.meta.url));
const BASE = "/nf-metro/";
const TYPES = {
  ".html": "text/html",
  ".js": "text/javascript",
  ".mjs": "text/javascript",
  ".css": "text/css",
  ".json": "application/json",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".wasm": "application/wasm",
  ".woff2": "font/woff2",
};

const server = createServer((request, response) => {
  const path = decodeURIComponent(new URL(request.url, "http://x").pathname);
  let file = path.startsWith(BASE)
    ? resolve(DIST, path.slice(BASE.length))
    : "";
  if (file && !file.startsWith(DIST.endsWith(sep) ? DIST : DIST + sep))
    file = "";
  if (file && existsSync(file) && statSync(file).isDirectory())
    file = join(file, "index.html");
  if (!file || !existsSync(file)) {
    response.writeHead(404).end();
    return;
  }
  response.writeHead(200, {
    "Content-Type": TYPES[extname(file)] || "application/octet-stream",
  });
  createReadStream(file).pipe(response);
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const origin = `http://127.0.0.1:${server.address().port}`;

const browser = await chromium.launch();
let failed = false;
try {
  const context = await browser.newContext();
  await context.addInitScript(() => {
    window.__violations = [];
    document.addEventListener("securitypolicyviolation", (e) =>
      window.__violations.push(`${e.violatedDirective} ${e.blockedURI}`),
    );
    localStorage.setItem("nf-metro-playground-welcome-v1", "seen");
  });
  const page = await context.newPage();
  await page.goto(`${origin}${BASE}playground/`);
  await page.waitForFunction(() => window.__nfMetroReady === true, null, {
    timeout: 180_000,
  });
  await page.locator("#preview svg").waitFor();
  await page.locator("#btn-report").click();
  await page.keyboard.press("Escape");
  await page.locator("button[data-open-modal]").first().click();
  await page.keyboard.type("theme");
  await page.locator(".pagefind-ui__result").first().waitFor();
  const csp = await page
    .locator('meta[http-equiv="Content-Security-Policy"]')
    .count();
  const violations = await page.evaluate(() => window.__violations);
  console.log(`policy meta tags: ${csp}; violations: ${violations.length}`);
  for (const violation of violations) console.log(`  ${violation}`);
  failed = csp !== 1 || violations.length > 0;
} finally {
  await browser.close();
  server.close();
}
process.exit(failed ? 1 : 0);
