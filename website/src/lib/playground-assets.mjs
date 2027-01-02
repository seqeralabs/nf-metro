// Third-party assets the playground loads. The Astro page and the e2e harness
// generator (playground-tests/build-harness.mjs) both read this list, so the
// tests load exactly what the site does. The integrity hashes were computed
// from the files cdnjs serves; changing a URL means recomputing its hash.
const CODEMIRROR = "https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16";

export const stylesheets = [
  {
    href: `${CODEMIRROR}/codemirror.min.css`,
    integrity:
      "sha384-zaeBlB/vwYsDRSlFajnDd7OydJ0cWk+c2OWybl3eSUf6hW2EbhlCsQPqKr3gkznT",
  },
  {
    href: `${CODEMIRROR}/addon/hint/show-hint.min.css`,
    integrity:
      "sha384-TU/qRI67N04B589luYdn1ZMRIGgJic3GB1WsvLJTRh92VO26vpxI4dCKiDtsR4fw",
  },
];

export const scripts = [
  {
    src: `${CODEMIRROR}/codemirror.min.js`,
    integrity:
      "sha384-ZYmwuq4n2gOcNxMSiJ6jyTj+BbIrilr7p6dlq6q5nmSWKmsH9UU4K1qqjycMkfmR",
  },
  {
    src: `${CODEMIRROR}/addon/mode/simple.min.js`,
    integrity:
      "sha384-5+aYjV0V2W3IwhAYp/9WOrGMv1TaYkCjnkkW7Hv3yJQo28MergRCSRaUIUzDUs2J",
  },
  {
    src: `${CODEMIRROR}/addon/hint/show-hint.min.js`,
    integrity:
      "sha384-qCnKPgNYgVO8RO19jShRRAfU75+KVnN1cQy+8CPX/TTwJsUEJ/EpnwKx2UOyLx8c",
  },
];

// The playground page's Content Security Policy, a defence in depth for the
// rendered map it injects as markup. GitHub Pages cannot send headers, so it
// travels as a <meta http-equiv>; `scriptHashes` lists the page's inline
// scripts, which the docs build hashes once the page is written. Workers are
// governed by their own (absent) policy, so Pyodide's WebAssembly and CDN
// loads in worker.js are unaffected; 'wasm-unsafe-eval' is for Pagefind's
// search, which runs WebAssembly on the page. A `selfContained` page (the
// embeddable one) loads nothing from another origin and has no such search.
export function contentSecurityPolicy(
  scriptHashes = [],
  { selfContained = false } = {},
) {
  const cdn = selfContained ? [] : ["https://cdnjs.cloudflare.com"];
  const wasm = selfContained ? [] : ["'wasm-unsafe-eval'"];
  return [
    "default-src 'self'",
    [
      "script-src 'self'",
      ...cdn,
      ...wasm,
      ...scriptHashes.map((hash) => `'${hash}'`),
    ].join(" "),
    ["style-src 'self' 'unsafe-inline'", ...cdn].join(" "),
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    "connect-src 'self'",
    "worker-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
}
