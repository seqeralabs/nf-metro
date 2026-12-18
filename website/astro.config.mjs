// @ts-check
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig, fontProviders } from "astro/config";
import starlight from "@astrojs/starlight";
import starlightLinksValidator from "starlight-links-validator";
import codeblocks, { linksValidatorExclude } from "starlight-codeblocks";
import sitemap from "@astrojs/sitemap";
import mermaid from "astro-mermaid";
import {
  metroVitePlugin,
  metroGeneratedAssetsIntegration,
} from "./src/lib/render-metro.mjs";
import { starlightGitFix } from "./src/lib/starlight-git-fix.mjs";
import { remarkRebaseLinks } from "./src/lib/rebase-links.mjs";
import { ogImageMetaTags } from "./src/lib/og-meta-tags.mjs";
import { GITHUB_URL, PAGES_ORIGIN } from "./src/repo";
import { contentSecurityPolicy } from "./src/lib/playground-assets.mjs";

// Expressive Code options (custom grammars + the codeblocks EC plugin) live in
// ec.config.mjs - the <Code> component requires them to be loadable separately.

// Canonical Pages origin (owner-specific value lives in src/repo).
const site = PAGES_ORIGIN;
// Versioned deploys live at /nf-metro/<latest|dev|x.y.z>/; the deploy workflow
// passes the target path via DOCS_BASE so each build's links self-resolve.
const base = process.env.DOCS_BASE ?? "/nf-metro/";

// The committed example .mmd files live at the repo root (../examples), one
// level above this Astro project. The guide imports them as raw strings so its
// code blocks stay in lockstep with the renders they document - single source
// of truth, no copy-paste drift. `@examples` aliases that dir; `fs.allow` opens
// it to the dev server (which otherwise restricts /@fs/ to the project root).
const examplesDir = fileURLToPath(new URL("../examples", import.meta.url));
const componentsDir = fileURLToPath(
  new URL("./src/components", import.meta.url),
);
const repoRoot = fileURLToPath(new URL("..", import.meta.url));

// Nextflow logo path from Simple Icons (CC0), 24x24.
const NEXTFLOW_ICON =
  "M.005 4.424V0c6.228.259 11.227 5.268 11.477 11.506H7.058C6.828 7.715 3.786 4.673.005 4.424m7.082 8.089h4.424C11.251 18.741 6.242 23.741.005 23.99v-4.423c3.79-.231 6.832-3.273 7.082-7.054m9.826-1.036h-4.424C12.749 5.249 17.758.25 23.995 0v4.424c-3.79.23-6.832 3.263-7.082 7.053m7.082 8.099V24c-6.228-.259-11.227-5.268-11.477-11.506h4.424c.23 3.791 3.272 6.833 7.053 7.082";

// The playground reads `#mmd=<base64url>` (UTF-8) on load. It runs in the
// browser with no repo on disk, so a `%%metro logo:` file path is a render error
// there; such a line is dropped and the map opens without its logo. A logo
// given entirely as data: URIs renders, so it is kept.
const LOGO_LINE = /^[ \t]*%%metro[ \t]+logo[ \t]*:(.*)(?:\r?\n|$)/gim;

// A map with hand edits (`%%metro edits:`) opens in Free edit, where they show.
const EDITS_LINE = /^[ \t]*%%metro[ \t]+edits:/m;

/** @param {string} code */
function playgroundUrl(code) {
  const source = code.replace(LOGO_LINE, (line, value) =>
    value
      .split("|")
      .map((/** @type {string} */ path) => path.trim())
      .every((path) => !path || path.startsWith("data:"))
      ? line
      : "",
  );
  const mode = EDITS_LINE.test(source) ? "?mode=free-edit" : "";
  return `${base}playground/${mode}#mmd=${Buffer.from(source).toString("base64url")}`;
}

// The playground's scripts and stylesheet are plain files in public/, served
// with a few minutes' HTTP caching. The page requests them with a hash of
// their contents (app.js passes it on to worker.js), so a deploy never mixes
// a fresh page with a cached script, or the reverse.
const playgroundDir = new URL("./public/playground/", import.meta.url);
const playgroundBuild = ["app.js", "worker.js", "style.css"]
  .reduce(
    (hash, file) => hash.update(readFileSync(new URL(file, playgroundDir))),
    createHash("sha256"),
  )
  .digest("hex")
  .slice(0, 12);

// Writes the playground page's Content Security Policy once the page is
// built, hashing whatever inline scripts Astro and Starlight put on it.
function playgroundCsp() {
  return {
    name: "playground-csp",
    hooks: {
      /** @param {{ dir: URL }} options */
      "astro:build:done": ({ dir }) => {
        const page = new URL("playground/index.html", dir);
        const html = readFileSync(page, "utf8");
        const hashes = new Set(
          [
            ...html.matchAll(
              /<script\b(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g,
            ),
          ].map(
            ([, body]) =>
              `sha256-${createHash("sha256").update(body).digest("base64")}`,
          ),
        );
        const meta = `<meta http-equiv="Content-Security-Policy" content="${contentSecurityPolicy([...hashes])}">`;
        const charset = /<meta charset="[^"]*"\s*\/?>/i;
        if (!charset.test(html))
          throw new Error("playground/index.html has no <meta charset>");
        writeFileSync(
          page,
          html.replace(charset, (tag) => tag + meta),
        );
      },
    },
  };
}

// Compare two dotted version strings (e.g. "0.7.2", "0.1") so the larger sorts
// first (descending). Missing patch components count as 0.
/** @param {string} a @param {string} b */
function compareVersionsDesc(a, b) {
  const pa = a.split(".").map(Number);
  const pb = b.split(".").map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const diff = (pb[i] ?? 0) - (pa[i] ?? 0);
    if (diff) return diff;
  }
  return 0;
}

// Build the Releases sidebar group from the release Markdown files on disk:
// an "Overview" link followed by `v<major>.<minor>.x` sub-groups, newest first.
// New release pages appear automatically - no manual sidebar edits needed.
function buildReleasesSidebar() {
  const dir = new URL("./src/content/docs/releases", import.meta.url);
  const versions = readdirSync(dir)
    .filter((file) => /\.mdx?$/.test(file) && !/^index\.mdx?$/.test(file))
    .map((file) => file.replace(/\.mdx?$/, ""))
    .sort(compareVersionsDesc);

  /** @type {Map<string, string[]>} */
  const groups = new Map();
  for (const version of versions) {
    const [major, minor] = version.split(".");
    const key = `v${major}.${minor}.x`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)?.push(version);
  }

  return [
    { label: "Overview", slug: "releases" },
    ...[...groups.entries()].map(([label, vers], index) => ({
      label,
      // Most recent version group stays expanded; older ones collapse by default.
      collapsed: index !== 0,
      items: vers.map((version) => ({
        label: `v${version}`,
        slug: `releases/${version}`,
      })),
    })),
  ];
}

// https://astro.build/config
export default defineConfig({
  site,
  base,
  // Astro's `redirects` keys are base-relative like sidebar `slug`s, but the
  // destination needs `base` prepended explicitly - it isn't applied for us.
  redirects: {
    "/dev/theming": `${base}light-dark`,
    "/theming": `${base}themes`,
  },
  markdown: {
    remarkPlugins: [[remarkRebaseLinks, { base }]],
  },
  vite: {
    // Renders `<path>.mmd?metro` imports to inline SVG via the nf-metro CLI.
    plugins: [starlightGitFix(), metroVitePlugin()],
    define: {
      "import.meta.env.PLAYGROUND_BUILD": JSON.stringify(playgroundBuild),
    },
    resolve: {
      alias: {
        "@examples": examplesDir,
        "@components": componentsDir,
      },
      // docs/ is symlinked into src/content/docs, so guide.mdx's real path sits
      // outside this project. Keep the symlinked path during resolution so its
      // bare imports (@astrojs/starlight/components) find website/node_modules.
      preserveSymlinks: true,
    },
    server: { fs: { allow: [repoRoot] } },
  },
  // Degular (Seqera display face) via Astro's Fonts API: self-hosts, emits the
  // @font-face + a metric-matched fallback, and (with <Font preload> in
  // src/components/Head.astro) preloads it to avoid the page-title FOUT.
  fonts: [
    {
      name: "Degular",
      cssVariable: "--nfm-degular",
      provider: fontProviders.local(),
      // The local provider reads its @font-face variants from `options`.
      options: {
        variants: [
          {
            weight: 600,
            style: "normal",
            src: ["./src/fonts/Degular-Semibold.woff2"],
          },
        ],
      },
    },
  ],
  integrations: [
    sitemap(),
    // Renders ```mermaid fences as diagrams. Must come BEFORE starlight so its
    // transform runs before Expressive Code claims the code block. autoTheme
    // follows Starlight's `data-theme` toggle (dark <-> light/neutral).
    mermaid({
      theme: "dark",
      autoTheme: true,
      mermaidConfig: { securityLevel: "loose" },
    }),
    starlight({
      plugins: [
        codeblocks({
          notation: {
            comments: {
              metro: ["%%"],
              mmd: ["%%"],
              mdx: ["{/* */}"],
              lark: ["//"],
            },
          },
          swatches: {
            shape: "rounded",
            size: "0.9em",
            // `%%metro line:` colours sit between `|` separators.
            byLanguage: {
              metro: { delimiters: { before: ["|"], after: ["|"] } },
              mmd: { delimiters: { before: ["|"], after: ["|"] } },
            },
          },
          fileIcons: {
            icons: { nextflow: NEXTFLOW_ICON },
            files: {
              ".nf": "nextflow",
              "nextflow.config": "nextflow",
              ".mmd": false,
            },
            languages: {
              nextflow: { icon: "nextflow", colour: "#0DC09D" },
              metro: { icon: false },
              mmd: { icon: false },
            },
          },
          playgrounds: {
            metro: {
              label: "Open in playground",
              url: ({ code }) => playgroundUrl(code),
            },
          },
        }),
        starlightLinksValidator({
          // Docs author internal links with the production `/nf-metro/` base;
          // remarkRebaseLinks rewrites that prefix to the active build base
          // before this validator runs, so cross-references validate against
          // real pages on every base. Only links the validator structurally
          // cannot resolve are excluded:
          // - gallery/, pipelines/ and playground/ are custom Astro routes, not
          //   Starlight content entries, so the validator can only see them as
          //   opaque custom pages.
          // - ../assets/*.mp4 are public/ static media, not navigable pages.
          // - _generated/metro/ holds <Metro>'s build-time raster/video
          //   exports (docs/formats.mdx), also static media rather than pages.
          exclude: ({ link }) =>
            linksValidatorExclude({ link }) ||
            link.startsWith(`${base}gallery`) ||
            link.startsWith(`${base}pipelines`) ||
            link.startsWith(`${base}playground`) ||
            link.includes("_generated/metro/") ||
            /^\.\.\/assets\/.+\.mp4$/.test(link),
        }),
      ],
      title: "nf-metro",
      description:
        "Metro-map-style SVG diagrams from Mermaid graph definitions with %%metro directives - for visualizing bioinformatics pipeline workflows.",
      favicon: "/favicon.svg",
      lastUpdated: true,
      // Site-wide OG preview; gallery/pipelines pages override with an image
      // of their own map (see their `frontmatter.head` in each page/route).
      head: ogImageMetaTags(`${site}${base}og/default.png`),
      // Expressive Code options (grammars + codeblocks EC plugin) are in ec.config.mjs.
      social: [
        {
          icon: "github",
          label: "GitHub",
          href: GITHUB_URL,
        },
      ],
      editLink: {
        baseUrl: `${GITHUB_URL}/edit/main/docs/`,
      },
      components: {
        Head: "./src/components/Head.astro",
        Header: "./src/components/Header.astro",
        ThemeSelect: "./src/components/ThemeSelect.astro",
        PageFrame: "./src/components/PageFrame.astro",
        PageTitle: "./src/components/PageTitle.astro",
        EditLink: "./src/components/EditLink.astro",
      },
      customCss: ["./src/styles/custom.css"],
      // The docs-nav sidebar. Identical on every page (including the custom home).
      sidebar: [
        {
          label: "Overview",
          items: [
            // Starlight prepends `base` to sidebar `link` values, so these are
            // base-relative ("/" -> "/nf-metro/"); passing `base` here doubled it.
            { label: "Home", link: "/" },
            { label: "Guide", slug: "guide" },
            { label: "Themes", slug: "themes" },
            { label: "Output formats", slug: "formats" },
            { label: "CLI reference", slug: "cli" },
            { label: "Gallery", link: "/gallery/" },
            { label: "nf-core pipelines", link: "/pipelines/" },
            {
              label: "Playground",
              link: "/playground/",
              badge: { text: "beta", variant: "caution" },
              // data-astro-reload forces a full navigation so the CDN scripts
              // (CodeMirror, Pyodide) and app.js re-initialise from scratch
              // instead of being skipped by Astro's ClientRouter.
              attrs: { target: "_self", "data-astro-reload": true },
            },
          ],
        },
        {
          label: "Embedding & data",
          items: [
            { label: "Embedding", slug: "embedding" },
            { label: "Embed contract", slug: "embed" },
            { label: "Light and dark mode", slug: "light-dark" },
            { label: "Data manifest", slug: "manifest" },
            { label: "Live progress", slug: "live" },
            { label: "Nextflow import", slug: "nextflow" },
            {
              label: "Snakemake import",
              slug: "snakemake",
              badge: "Experimental",
            },
            { label: "CI & automation", slug: "automation" },
            { label: "How it's built", slug: "how-its-built" },
          ],
        },
        {
          label: "Internals",
          collapsed: true,
          // Labels + order come from each page's `sidebar` frontmatter in dev/.
          items: [{ autogenerate: { directory: "dev" } }],
        },
        { label: "Contributing", slug: "contributing" },
        { label: "Credits", slug: "credits" },
        {
          label: "Releases",
          collapsed: true,
          // Built from the release Markdown files on disk (see buildReleasesSidebar).
          items: buildReleasesSidebar(),
        },
      ],
    }),
    metroGeneratedAssetsIntegration(),
    playgroundCsp(),
  ],
});
