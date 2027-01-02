const { test, expect } = require("@playwright/test");
const AxeBuilder = require("@axe-core/playwright").default;
const fs = require("fs");
const path = require("path");

// One shared page booted once: the Pyodide cold-start is too slow to repeat per
// test. Tests run serially and each leaves the editor in a known state.
test.describe.configure({ mode: "serial" });

let page;

async function waitReady(p) {
  await p.waitForFunction(() => window.__nfMetroReady === true, null, {
    timeout: 160_000,
  });
}

// Map-wide controls live in the Map settings panel, which shows while
// nothing is selected.
async function openMapSettings() {
  await page.evaluate(() => {
    window.__nfMetro.setMode("select");
    window.__nfMetro.select(null);
    const toggle = document.getElementById("btn-map-settings");
    if (toggle.getAttribute("aria-pressed") !== "true") toggle.click();
  });
}

// Layout controls live in a collapsed <details> in Map settings; open it
// before driving them.
async function openAdvanced() {
  await openMapSettings();
  await page.evaluate(() => {
    document.getElementById("advanced").open = true;
  });
}

// Save and Export actions sit in <details> menus.
async function clickMenuItem(id) {
  await page.evaluate((itemId) => {
    document.getElementById(itemId).closest("details").open = true;
  }, id);
  await page.locator(`#${id}`).click();
}

async function suppressNextPopup() {
  await page.evaluate(() => {
    const open = window.open;
    window.open = () => {
      window.open = open;
      return null;
    };
  });
}

async function replaceEditorText(source) {
  await page.locator(".CodeMirror").click();
  await page.keyboard.press(
    process.platform === "darwin" ? "Meta+A" : "Control+A",
  );
  await page.keyboard.insertText(source);
}

// Every request the shared page (and any reload of it) makes to PyPI.
const pypiRequests = [];

test.beforeAll(async ({ browser }) => {
  // axe needs the page to come from an explicit context.
  page = await (await browser.newContext()).newPage();
  page.on("request", (request) => {
    if (/^https:\/\/(pypi\.org|files\.pythonhosted\.org)\//.test(request.url()))
      pypiRequests.push(request.url());
  });
  await page.addInitScript(() => {
    window.__nfCspViolations = [];
    document.addEventListener("securitypolicyviolation", (e) =>
      window.__nfCspViolations.push(`${e.violatedDirective} ${e.blockedURI}`),
    );
  });
  await page.goto("/harness.html");
  await waitReady(page);
  if (await page.locator("#welcome-modal").isVisible()) {
    await page.locator("#welcome-new").click();
  }
});

test.afterAll(async () => {
  await page.context().close();
});

test("service worker precaches pyodide.js during install", async () => {
  // By the time Pyodide has fully booted, the SW install has long since completed.
  const cached = await page.evaluate(async () => {
    const keys = await caches.keys();
    const name = keys.find((k) => k.startsWith("nfm-playground-"));
    if (!name) return false;
    const cache = await caches.open(name);
    const entries = await cache.keys();
    return entries.some((req) => req.url.includes("pyodide.js"));
  });
  expect(cached).toBe(true);
});

test("boots and renders the seed map", async () => {
  await expect(page.locator("#preview svg")).toHaveCount(1);
  await expect(page.locator("#preview")).toContainText("Reads");
  await expect(page.locator("#preview")).toContainText("FastQC");
  await expect(page.locator("#preview")).toContainText("BAM");
  await expect(page.locator("#error")).toBeHidden();
});

test("standalone harness fills the browser viewport", async () => {
  const dimensions = await page.evaluate(() => ({
    appHeight: document.querySelector(".nfm-playground").getBoundingClientRect()
      .height,
    viewportHeight: window.innerHeight,
  }));
  expect(dimensions.appHeight).toBeGreaterThanOrEqual(
    dimensions.viewportHeight - 1,
  );
});

test("renderer startup message does not show the obsolete download warning", async () => {
  await expect(page.locator("body")).not.toContainText(
    "First load fetches the WASM runtime",
  );
});

test("live edit re-renders with the new station", async () => {
  const source =
    "%%metro line: main | Main | #c792ea\n" +
    "graph LR\n" +
    "    align[Align] -->|main| brandnew[BrandNew]\n";

  await replaceEditorText(source);

  await expect(page.locator("#preview")).toContainText("BrandNew");
  await expect(page.locator("#error")).toBeHidden();
});

test("animate toggle adds motion elements", async () => {
  await openMapSettings();
  const balls = page.locator('#preview circle[style*="offset-path"]');
  await expect(balls).toHaveCount(0);
  await page.locator("#opt-animate").check();
  await expect.poll(async () => balls.count()).toBeGreaterThan(0);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).toContain(
    "%%metro animate: true",
  );
  await page.locator("#opt-animate").uncheck();
  await expect(balls).toHaveCount(0);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).not.toContain(
    "%%metro animate:",
  );
});

test("a map's own animate and directional directives tick their boxes", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro animate: true\n%%metro directional: true\n%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-animate")).toBeChecked();
  await expect(page.locator("#opt-directional")).toBeChecked();
  await expect
    .poll(async () =>
      page.locator('#preview circle[style*="offset-path"]').count(),
    )
    .toBeGreaterThan(0);
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-animate")).not.toBeChecked();
});

test("layout options are disclosed in their dedicated control panel", async () => {
  await openMapSettings();
  await page.evaluate(() => (document.getElementById("advanced").open = false));
  await expect(page.locator("#opt-line-spread")).toBeHidden();
  await openAdvanced();
  await expect(page.locator("#opt-line-spread")).toBeVisible();
});

test("directional toggle adds direction markers", async () => {
  await openMapSettings();
  const markers = page.locator('#preview [class*="metro-direction-"]');
  await expect(markers).toHaveCount(0);

  await page.locator("#opt-directional").check();
  await expect.poll(async () => markers.count()).toBeGreaterThan(0);
  await expect(page.locator("#error")).toBeHidden();

  await page.locator("#opt-directional").uncheck();
  await expect(markers).toHaveCount(0);
});

test("brand dropdown writes the %%metro theme directive and re-renders", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  const before = await page.locator("#preview").innerHTML();

  await page.locator("#opt-theme").selectOption("seqera");
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("%%metro theme: seqera");
  await expect
    .poll(async () => page.locator("#preview").innerHTML())
    .not.toBe(before);

  await page.locator("#opt-theme").selectOption("default");
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .not.toContain("%%metro theme:");
  expect(await page.evaluate(() => window.__nfMetro.getValue())).not.toContain(
    "%%metro style:",
  );
});

test("brand dropdown syncs from the source style directive", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro theme: seqera\n%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-theme")).toHaveValue("seqera");

  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-theme")).toHaveValue("default");
});

test("a built-in theme outside the picker renders as the map's own style", async () => {
  await openMapSettings();
  await expect(
    page.locator('#opt-theme option[value="transparent"]'),
  ).toHaveCount(0);
  const plain =
    "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n";
  await page.evaluate((m) => window.__nfMetro.setValue(m), plain);
  await renderIdle();
  const defaultSvg = await page.locator("#preview").innerHTML();
  const options = await page.evaluate(
    (m) =>
      new Promise((resolve) => {
        const post = renderWorker.postMessage.bind(renderWorker);
        renderWorker.postMessage = (message) => {
          if (message.type === "render") {
            renderWorker.postMessage = post;
            resolve(JSON.parse(message.options));
          }
          post(message);
        };
        window.__nfMetro.setValue(`%%metro theme: transparent\n${m}`);
        window.__nfMetro.render();
      }),
    plain,
  );
  expect(options).not.toHaveProperty("theme");
  await expect(page.locator("#opt-theme")).toHaveValue("");
  await expect
    .poll(async () => page.locator("#preview").innerHTML())
    .not.toBe(defaultSvg);
  await expect(page.locator("#error")).toBeHidden();
  await page.evaluate((m) => window.__nfMetro.setValue(m), plain);
});

test("mode dropdown writes the %%metro mode directive and re-renders", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  const before = await page.locator("#preview").innerHTML();

  // Pick the mode the page is not already showing (the default tracks the UI
  // theme), so the render genuinely changes.
  const start =
    (await page.locator("#opt-mode").inputValue()) ||
    (await page.evaluate(() =>
      document.documentElement.dataset.theme === "light" ? "light" : "dark",
    ));
  const other = start === "dark" ? "light" : "dark";
  await page.locator("#opt-mode").selectOption(other);
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain(`%%metro mode: ${other}`);
  await expect
    .poll(async () => page.locator("#preview").innerHTML())
    .not.toBe(before);
});

test("mode dropdown syncs from the source mode directive", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro mode: light\n%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-mode")).toHaveValue("light");
});

test("auto mode follows the site theme and drops the mode directive", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro mode: dark\n%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-mode")).toHaveValue("dark");
  await page.locator("#opt-mode").selectOption("");
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .not.toContain("%%metro mode:");
  const scheme = () =>
    page.evaluate(
      () => getComputedStyle(document.getElementById("preview")).colorScheme,
    );
  const original = await page.evaluate(
    () => document.documentElement.dataset.theme,
  );
  for (const theme of ["light", "dark"]) {
    await page.evaluate(
      (t) => (document.documentElement.dataset.theme = t),
      theme,
    );
    await expect.poll(scheme).toBe(theme);
  }
  await page.evaluate(
    (t) => (document.documentElement.dataset.theme = t),
    original,
  );
});

test("debug toggle adds the debug overlay", async () => {
  await openMapSettings();
  // A sectioned map has ports/waypoints for the overlay to draw.
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n" +
        "  subgraph s1 [One]\n    n1[N1]\n  end\n" +
        "  subgraph s2 [Two]\n    n2[N2]\n  end\n" +
        "  n1 -->|a| n2\n",
    ),
  );
  const before = await page.locator("#preview").innerHTML();
  await page.locator("#opt-debug").check();
  await expect
    .poll(async () => page.locator("#preview").innerHTML())
    .not.toBe(before);
  await page.locator("#opt-debug").uncheck();
});

test("layout controls write %%metro directives and sync from source", async () => {
  await openAdvanced();
  const getValue = () => page.evaluate(() => window.__nfMetro.getValue());
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );

  // choice -> writes directive, then "auto" removes it
  await page.locator("#opt-line-spread").selectOption("rails");
  await expect.poll(getValue).toContain("%%metro line_spread: rails");
  await page.locator("#opt-line-spread").selectOption("");
  await expect.poll(getValue).not.toContain("line_spread");

  // bool -> writes true, unchecking removes it
  await page.locator("#opt-center-ports").check();
  await expect.poll(getValue).toContain("%%metro center_ports: true");
  await page.locator("#opt-center-ports").uncheck();
  await expect.poll(getValue).not.toContain("center_ports");

  // number -> writes the value and re-renders
  const fontScale = page.locator("#opt-font-scale");
  await fontScale.fill("1.5");
  await page.evaluate(() => window.syncDirectiveControls());
  await expect(fontScale).toHaveValue("1.5");
  await fontScale.blur();
  await expect.poll(getValue).toContain("%%metro font_scale: 1.5");

  // controls sync FROM a source directive
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line_spread: centered\n%%metro center_ports: true\n" +
        "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(page.locator("#opt-line-spread")).toHaveValue("centered");
  await expect(page.locator("#opt-center-ports")).toBeChecked();
});

test("snippet button inserts valid boilerplate and still renders", async () => {
  await page.locator("#btn-line").click();
  await expect(page.locator("#error")).toBeHidden();
  expect(await page.locator("#preview svg").count()).toBe(1);
});

test("Nextflow DAG import converts the seeded sample into a metro map", async () => {
  await page.locator("#btn-convert").click();
  await expect(page.locator("#convert-modal")).toBeVisible();
  // Docs link points at the Nextflow import guide.
  await expect(
    page.locator('#convert-modal a[href="../nextflow/"]'),
  ).toHaveCount(1);
  // The box is pre-filled with a sample DAG, like the editor's starter map.
  await expect(page.locator("#convert-text")).toHaveValue(/flowchart/);

  // Convert the seeded sample directly.
  await page.locator("#convert-submit").click();
  await expect(page.locator("#convert-modal")).toBeHidden();
  const value = await page.evaluate(() => window.__nfMetro.getValue());
  expect(value).toContain("%%metro");
  expect(value.toLowerCase()).toContain("fastqc");
  await expect
    .poll(async () => page.locator("#preview [data-line-id]").count())
    .toBeGreaterThan(0);
});

test("line color swatch rewrites the hex in the editor", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #abcdef\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  const swatch = '#line-colors label[title="A (#abcdef)"] input[type="color"]';
  await expect(page.locator(swatch)).toBeVisible();
  await page.evaluate((selector) => {
    const input = document.querySelector(selector);
    input.value = "#123456";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }, swatch);
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("#123456");
});

test("a swatch pins an uncoloured line, and reset returns it to the theme", async () => {
  await openMapSettings();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  const swatch =
    '#line-colors label[title="A (theme colour)"] input[type="color"]';
  await expect(page.locator(swatch)).toBeVisible();
  await page.evaluate((selector) => {
    const input = document.querySelector(selector);
    input.value = "#123456";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }, swatch);
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("%%metro line: a | A | #123456");
  await page
    .locator('#line-colors .swatch-item[data-line-id="a"] .swatch-reset')
    .click();
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("%%metro line: a | A\n");
});

test("a hint counts the lines with their own colours and the button hands them to the theme", async () => {
  await openMapSettings();
  const hint = page.locator("#pinned-colors-hint");
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(hint).toBeHidden();

  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #123456 | dashed\n" +
        "%%metro line: b | B | #0570b0, #7ab8e6 | inactive\n" +
        "%%metro line: c | C\n" +
        "graph LR\n  n1[N1] -->|a,b,c| n2[N2]\n",
    ),
  );
  await expect(hint).toBeVisible();
  await expect(hint).toContainText("2 lines have their own colors");

  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | dashd\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(hint).toBeHidden();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #123456 | dashed\n" +
        "%%metro line: b | B | #0570b0, #7ab8e6 | inactive\n" +
        "%%metro line: c | C\n" +
        "graph LR\n  n1[N1] -->|a,b,c| n2[N2]\n",
    ),
  );
  await expect(hint).toContainText("2 lines have their own colors");

  await page.locator("#btn-theme-colors").click();
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain(
      "%%metro line: a | A | dashed\n%%metro line: b | B | inactive\n%%metro line: c | C\n",
    );
  await expect(hint).toBeHidden();
});

test("Reset all in the line colours header hands every pinned colour to the theme", async () => {
  await openMapSettings();
  const reset = page.locator("#btn-reset-line-colors");
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    ),
  );
  await expect(reset).toBeHidden();
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #123456 | dashed\n" +
        "%%metro line: b | B | #0570b0, #7ab8e6\n" +
        "graph LR\n  n1[N1] -->|a,b| n2[N2]\n",
    ),
  );
  await expect(reset).toBeVisible();
  await reset.click();
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("%%metro line: a | A | dashed\n%%metro line: b | B\n");
  await expect(reset).toBeHidden();
});

test("syntax error surfaces inline and keeps the last good render", async () => {
  const valid =
    "%%metro line: a | A | #f00\n" +
    "graph LR\n" +
    "  stable[Stable Good] -->|a| n2[N2]\n";
  await replaceEditorText(valid);
  await expect(page.locator("#preview")).toContainText("Stable Good");
  await expect(page.locator("#error")).toBeHidden();
  const good = await page.locator("#preview").innerHTML();

  // A self-referential cycle the layout engine rejects.
  await replaceEditorText(valid + "  n2 -->|a| stable\n");
  await expect(page.locator("#error")).toBeVisible();
  await expect(page.locator("#error strong")).toHaveText("Source error");
  // Preview is untouched: the broken edit did not blank it.
  expect(await page.locator("#preview").innerHTML()).toBe(good);
});

// 1x1 red PNG, used as a stand-in logo upload.
const TINY_PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4" +
  "nGNgYAAAAAMAASsJTYQAAAAASUVORK5CYII=";

test("a relative logo path with no upload renders a placeholder", async () => {
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro logo: does/not/exist.png\n%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    );
  });
  await expect(page.locator("#render-status")).toContainText("placeholder");
  await expect(page.locator("#error")).toBeHidden();
  await expect(page.locator("#preview svg image")).toHaveCount(1);
});

test("a logo path outside the map gets a friendly hint", async () => {
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro logo: /does/not/exist.png\n%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    );
  });
  await expect(page.locator("#error")).toContainText("not found");
  await expect(page.locator("#error")).toContainText("Logo button");
});

// The Logo button opens the legend's (or the logo's) panel in free edit,
// whose Add/Change logo button opens the dialog. Back in Select mode after,
// as the tests that share this page expect.
async function openLogoDialog() {
  await page.locator("#btn-logo").click();
  const modal = page.locator("#logo-modal");
  if (!(await modal.isVisible())) await page.locator("#prop-logo-file").click();
  await expect(modal).toBeVisible();
  await page.evaluate(() => window.__nfMetro.setMode("select"));
}

test("attaching a logo embeds it as a data URI and renders it", async () => {
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    );
  });

  await openLogoDialog();
  await expect(page.locator("#logo-submit")).toBeDisabled();

  await page.locator("#logo-file").setInputFiles({
    name: "logo.png",
    mimeType: "image/png",
    buffer: Buffer.from(TINY_PNG_BASE64, "base64"),
  });
  await expect(page.locator("#logo-preview")).toBeVisible();
  await expect(page.locator("#logo-submit")).toBeEnabled();

  await page.locator("#logo-submit").click();
  await expect(page.locator("#logo-modal")).toBeHidden();
  await expect(page.locator("#error")).toBeHidden();

  const value = await page.evaluate(() => window.__nfMetro.getValue());
  expect(value).toContain("%%metro logo: data:image/png;base64,");
  await expect(page.locator("#preview svg image")).toHaveCount(1);

  // Removing it clears the directive and the embedded image.
  await openLogoDialog();
  await page.locator("#logo-remove").click();
  await expect(page.locator("#preview svg image")).toHaveCount(0);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).not.toContain(
    "%%metro logo:",
  );
});

test("SVG and PNG export produce non-empty downloads", async () => {
  // Restore a valid map after the error test.
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    );
  });
  await expect(page.locator("#preview svg")).toHaveCount(1);

  const [svg] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-svg"),
  ]);
  expect(svg.suggestedFilename()).toMatch(/\.svg$/);

  const [png] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-png"),
  ]);
  expect(png.suggestedFilename()).toMatch(/\.png$/);
  const fs = require("fs");
  const stat = fs.statSync(await png.path());
  expect(stat.size).toBeGreaterThan(0);
});

test("zoom controls scale the preview and Fit resets", async () => {
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  zn1[ZN1] -->|a| zn2[ZN2]\n",
    ),
  );
  await expect(
    page.locator('#preview [data-station-id="zn1"]').first(),
  ).toBeVisible();

  const svgWidth = () =>
    page
      .locator("#preview svg")
      .evaluate((s) => s.getBoundingClientRect().width);
  const fitWidth = await svgWidth();

  await page.locator("#zoom-in").click();
  await expect.poll(svgWidth).toBeGreaterThan(fitWidth + 1);
  await expect(page.locator("#preview")).toHaveClass(/zoomed/);

  await page.locator("#zoom-fit").click();
  await expect(page.locator("#preview")).not.toHaveClass(/zoomed/);
  await expect.poll(svgWidth).toBeLessThanOrEqual(fitWidth + 1);
});

test("example dropdown loads a chosen example and renders it", async () => {
  const select = page.locator("#example-select");
  // Manifest populated the dropdown beyond the placeholder + starter.
  expect(await select.locator("option").count()).toBeGreaterThan(2);
  // Entries are grouped into multiple <optgroup>s.
  expect(await select.locator("optgroup").count()).toBeGreaterThan(1);

  await select.focus();
  await select.selectOption("rnaseq_auto");
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("graph");
  await expect(select).toBeFocused();
  await expect
    .poll(async () => page.locator("#preview [data-line-id]").count())
    .toBeGreaterThan(0);
  // Action menu resets to its placeholder after loading.
  await expect(select).toHaveValue("");

  // The starter entry is always available even without the manifest.
  await select.selectOption("__seed__");
  await expect
    .poll(async () => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("Example Pipeline");
});

test("bug report builds a prefilled GitHub issue with the map and explanation", async () => {
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro line: q | Q | #abc\ngraph LR\n  uniquenode[Unique] -->|q| other[Other]\n",
    );
  });
  await suppressNextPopup();

  await page.locator("#btn-report").click();
  await expect(page.locator("#report-modal")).toBeVisible();
  // The explanation is mandatory: submit stays disabled until it's filled.
  await expect(page.locator("#report-submit")).toBeDisabled();

  await page
    .locator("#report-text")
    .fill("Edge renders backwards from uniquenode");
  await expect(page.locator("#report-submit")).toBeEnabled();
  await page.locator("#report-submit").click();

  await expect(page.locator("#report-modal")).toBeHidden();
  await expect
    .poll(() => page.evaluate(() => window.__nfMetroLastIssueUrl))
    .toEqual(expect.stringContaining("github.com"));
  const issueUrl = await page.evaluate(() => window.__nfMetroLastIssueUrl);
  const u = new URL(issueUrl);
  expect(u.host).toBe("github.com");
  expect(u.pathname).toBe("/seqeralabs/nf-metro/issues/new");
  expect(u.searchParams.get("labels")).toBe("playground");
  const body = u.searchParams.get("body");
  expect(body).toContain("Edge renders backwards from uniquenode");
  expect(body).toContain("uniquenode[Unique]");
  expect(body).toContain("#mmd-gz=");
});

test("bug report URL stays within GitHub's request limit", async () => {
  const source = fs.readFileSync(
    path.join(
      __dirname,
      "../../examples/topologies/packed_cell_right_exit_left_entry_wrap.mmd",
    ),
    "utf8",
  );
  await page.evaluate((value) => {
    window.__nfMetro.setValue(value);
    window.__nfMetroLastIssueUrl = null;
  }, source);
  await suppressNextPopup();

  await page.locator("#btn-report").click();
  await page.locator("#report-text").fill("Genomeassembler map renders badly");
  await page.locator("#report-submit").click();

  await expect
    .poll(() => page.evaluate(() => window.__nfMetroLastIssueUrl))
    .toEqual(expect.stringContaining("github.com"));
  const issueUrl = await page.evaluate(() => window.__nfMetroLastIssueUrl);
  expect(issueUrl.length).toBeLessThanOrEqual(7500);
  expect(new URL(issueUrl).searchParams.get("body")).toContain("#mmd-gz=");
});

test("share link round-trips the editor content", async () => {
  const source = await page.evaluate(() => {
    const v = "%%metro line: z | Z | #0af\ngraph LR\n  s1[S1] -->|z| s2[S2]\n";
    window.__nfMetro.setValue(v);
    return v;
  });
  await page.locator("#btn-share").click();
  await page.waitForFunction(() => location.hash.includes("mmd-gz="));
  const url = await page.evaluate(() => location.href);
  expect(url).toContain("#mmd-gz=");

  await page.goto("about:blank");
  await page.goto(url);
  await waitReady(page);
  const restored = await page.evaluate(() => window.__nfMetro.getValue());
  expect(restored).toBe(source);
  await expect.poll(() => page.evaluate(() => location.hash)).toBe("");

  // An edit after opening the link survives a reload instead of reverting to
  // the link's map.
  const edited = source + "  s2 -->|z| s3[S3]\n";
  await page.evaluate((v) => window.__nfMetro.setValue(v), edited);
  await page.waitForTimeout(1500);
  await page.reload();
  await waitReady(page);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).toBe(edited);
  // A link opened in a tab already on the playground loads its map too.
  await page.evaluate((h) => (location.hash = h), new URL(url).hash);
  await expect
    .poll(() => page.evaluate(() => window.__nfMetro.getValue()))
    .toBe(source);
  await expect.poll(() => page.evaluate(() => location.hash)).toBe("");
});

test("a share link sizes the placeholder for an uploaded logo it leaves out", async ({
  browser,
}) => {
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    );
  });
  const png = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = 400;
    canvas.height = 100;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#c33";
    ctx.fillRect(0, 0, 400, 100);
    return canvas.toDataURL("image/png").split(",")[1];
  });
  await openLogoDialog();
  await page.locator("#logo-path").fill("../docs/images/wide_logo.png");
  await page.locator("#logo-file").setInputFiles({
    name: "wide_logo.png",
    mimeType: "image/png",
    buffer: Buffer.from(png, "base64"),
  });
  await page.locator("#logo-submit").click();
  const aspect = (p) =>
    p
      .locator("#preview svg image")
      .first()
      .evaluate(
        (img) => img.getAttribute("width") / img.getAttribute("height"),
      );
  await expect.poll(() => aspect(page)).toBeCloseTo(4, 1);

  const url = await page.evaluate(() => window.__nfMetro.shareUrl());
  expect(url).toContain("logos=");
  expect(url).not.toContain(png.slice(20, 60));
  expect(url.length).toBeLessThan(2000);

  const context = await browser.newContext();
  const recipient = await context.newPage();
  await recipient.goto(url);
  await waitReady(recipient);
  await expect(recipient.locator("#render-status")).toContainText(
    "placeholder",
  );
  await expect.poll(() => aspect(recipient)).toBeCloseTo(4, 1);
  const forwarded = await recipient.evaluate(() => window.__nfMetro.shareUrl());
  const logosParam = (link) =>
    new URLSearchParams(new URL(link).hash.slice(1)).get("logos");
  expect(logosParam(url)).toBe("..%2Fdocs%2Fimages%2Fwide_logo.png:400x100");
  expect(logosParam(forwarded)).toBe(logosParam(url));
  await context.close();
});

test("share link round-trips an attached logo", async () => {
  await page.evaluate(() => {
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  n1[N1] -->|a| n2[N2]\n",
    );
  });
  await openLogoDialog();
  await page.locator("#logo-file").setInputFiles({
    name: "logo.png",
    mimeType: "image/png",
    buffer: Buffer.from(TINY_PNG_BASE64, "base64"),
  });
  await page.locator("#logo-submit").click();
  await expect(page.locator("#preview svg image")).toHaveCount(1);
  const source = await page.evaluate(() => window.__nfMetro.getValue());

  await page.locator("#btn-share").click();
  await page.waitForFunction(() => location.hash.includes("mmd-gz="));
  const url = await page.evaluate(() => location.href);

  // A full navigation to the shared URL starts from no prior editor state, so
  // it stands in for the recipient opening the link cold: the logo must
  // render with no network/disk access since the data URI travels entirely
  // inside the link itself.
  await page.goto(url);
  await waitReady(page);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).toBe(source);
  await expect(page.locator("#preview svg image")).toHaveCount(1);
});

// A two-section map used by the graphical-editing tests below.
const EDIT_MAP =
  "%%metro line: a | A | #f00\n" +
  "%%metro line: b | B | #0af\n" +
  "graph LR\n" +
  "  subgraph s1 [One]\n" +
  "    n1[N1]\n" +
  "    n2[N2]\n" +
  "    n1 -->|a| n2\n" +
  "  end\n" +
  "  subgraph s2 [Two]\n" +
  "    n3[N3]\n" +
  "  end\n" +
  "  n2 -->|a| n3\n";

const getValue = () => page.evaluate(() => window.__nfMetro.getValue());

async function closeMapSettings() {
  await page.evaluate(() => {
    const toggle = document.getElementById("btn-map-settings");
    if (toggle.getAttribute("aria-pressed") === "true") toggle.click();
  });
}

async function loadEditMap() {
  await closeMapSettings();
  await page.evaluate((m) => {
    window.__nfMetro.setMode("select");
    window.__nfMetro.setValue(m);
  }, EDIT_MAP);
  await renderIdle();
  await expect(
    page.locator('#preview [data-station-id="n1"]').first(),
  ).toBeVisible();
}

test("edit-mode buttons toggle and update the hint", async () => {
  await loadEditMap();
  await page.locator('.mode-btn[data-mode="add-edge"]').click();
  await expect(page.locator('.mode-btn[data-mode="add-edge"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(page.locator('.mode-btn[data-mode="select"]')).toHaveAttribute(
    "aria-pressed",
    "false",
  );
  await expect(page.locator("#edit-hint")).toContainText(/source station/i);
  await page.locator('.mode-btn[data-mode="select"]').click();
  await expect(page.locator('.mode-btn[data-mode="add-edge"]')).toHaveAttribute(
    "aria-pressed",
    "false",
  );
});

test("clicking a station selects it and shows the property panel", async () => {
  await loadEditMap();
  await expect(page.locator("#prop-panel")).toBeHidden();
  await page.locator('#preview [data-station-id="n1"]').first().click();
  await expect(page.locator("#prop-panel")).toBeVisible();
  await expect(page.locator("#prop-kind")).toHaveText("station");
  await expect(page.locator("#prop-body")).toContainText("id: n1");
  await page.locator("#prop-close").click();
  await expect(page.locator("#prop-panel")).toBeHidden();
});

test("add-station writes a node into the chosen section", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.addStationToSection("s2"));
  expect(await getValue()).toMatch(
    /subgraph s2 \[Two\][\s\S]*node1\[New node\][\s\S]*end/,
  );
  await expect(
    page.locator('#preview [data-station-id="node1"]').first(),
  ).toBeVisible();
  await expect(page.locator("#prop-body")).toContainText("id: node1");
});

test("connect inserts an edge between two stations", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.connect("n1", "n3", "b"));
  expect(await getValue()).toContain("n1 -->|b| n3");
});

test("add-section appends a new subgraph block and renders it", async () => {
  await loadEditMap();
  await page.locator("#btn-add-section").click();
  expect(await getValue()).toMatch(/subgraph section1 \[New Section\]/);
  await expect(
    page.locator('#preview [data-section-id="section1"]').first(),
  ).toBeVisible();
});

test("rename station rewrites its label and keeps the id", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.renameStation("n1", "Renamed"));
  expect(await getValue()).toContain("n1[Renamed]");
});

test("reassign edge line rewrites the line token", async () => {
  await loadEditMap();
  await page.evaluate(() => {
    const edge = window.__nfMetro
      .parseEdges()
      .find((e) => e.src === "n1" && e.tgt === "n2");
    window.__nfMetro.reassignEdgeLine(edge.lineNo, "b");
  });
  expect(await getValue()).toContain("n1 -->|b| n2");
});

test("section grid directive is written then cleared", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.setSectionGrid("s1", 1, 0));
  expect(await getValue()).toContain("%%metro grid: s1 | 1,0");
  await page.evaluate(() => window.__nfMetro.setSectionGrid("s1", null));
  expect(await getValue()).not.toContain("grid: s1");
});

test("delete edge removes its line", async () => {
  await loadEditMap();
  await page.evaluate(() => {
    const edge = window.__nfMetro
      .parseEdges()
      .find((e) => e.src === "n2" && e.tgt === "n3");
    window.__nfMetro.deleteEdge(edge.lineNo);
  });
  expect(await getValue()).not.toContain("n2 -->|a| n3");
});

test("delete station removes its declaration and incident edges", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.deleteStation("n2"));
  const v = await getValue();
  expect(v).not.toContain("n2[N2]");
  expect(v).not.toContain("-->|a| n2");
  expect(v).not.toContain("n2 -->|a| n3");
  await expect(page.locator("#error")).toBeHidden();
});

test("a multi-line graphical edit undoes in one step", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.deleteSection("s1"));
  expect(await getValue()).not.toContain("subgraph s1");
  await page.evaluate(() => document.getElementById("btn-undo").click());
  expect(await getValue()).toBe(EDIT_MAP);
});

test("names with $ sequences are written literally", async () => {
  await loadEditMap();
  await page.evaluate(() => {
    window.__nfMetro.renameStation("n1", "Cost $1 and $&");
    window.__nfMetro.renameSection("s2", "Two $1");
  });
  const value = await getValue();
  expect(value).toContain("n1[Cost $1 and $&]");
  expect(value).toContain("subgraph s2 [Two $1]");
});

test("delete section removes the block and its inter-section edges", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.deleteSection("s2"));
  const v = await getValue();
  expect(v).not.toContain("subgraph s2");
  expect(v).not.toContain("n3[N3]");
  expect(v).not.toContain("n2 -->|a| n3");
});

test("clicking an in-section edge selects it as an edge", async () => {
  await loadEditMap();
  // The first route element is the n1->n2 in-section edge, whose endpoints sit
  // on both stations, so it resolves to a specific edge rather than the line. A
  // positional click at the stroke centre matches a real click on a thin route
  // (element-level .click() is flaky on near-zero-height SVG paths).
  const route = page.locator('#preview [data-line-id="a"]').first();
  await expect(route).toBeAttached();
  // A straight route's box has zero height, so take its midpoint from the
  // path itself rather than from boundingBox().
  const mid = await route.evaluate((path) => {
    const p = path.getPointAtLength(path.getTotalLength() / 2);
    const m = path.getScreenCTM();
    return { x: m.a * p.x + m.c * p.y + m.e, y: m.b * p.x + m.d * p.y + m.f };
  });
  await page.mouse.click(mid.x, mid.y);
  await expect(page.locator("#prop-panel")).toBeVisible();
  await expect(page.locator("#prop-kind")).toHaveText("edge");
  await expect(page.locator("#prop-body")).toContainText("n1");
  await expect(page.locator("#prop-body")).toContainText("n2");
});

test("splitting an edge inserts a station between its endpoints", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.splitEdge("n1", "n2", "a"));
  const v = await getValue();
  expect(v).toContain("n1 -->|a| node1");
  expect(v).toContain("node1 -->|a| n2");
  expect(v).toContain("node1[New node]");
  expect(v).not.toContain("n1 -->|a| n2");
  await expect(
    page.locator('#preview [data-station-id="node1"]').first(),
  ).toBeVisible();
});

test("splitting a multi-line edge keeps every line on both halves", async () => {
  await page.evaluate(() =>
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\n%%metro line: b | B | #0af\n" +
        "graph LR\n  subgraph s [S]\n    x[X]\n    y[Y]\n    x -->|a,b| y\n  end\n",
    ),
  );
  await expect(
    page.locator('#preview [data-station-id="x"]').first(),
  ).toBeVisible();
  await page.evaluate(() => window.__nfMetro.splitEdge("x", "y", "a"));
  const v = await getValue();
  expect(v).toContain("x -->|a,b| node1");
  expect(v).toContain("node1 -->|a,b| y");
});

test("the line panel offers add and delete on each edge", async () => {
  await loadEditMap();
  // Clicking an inter-section route selects the line; its edge list carries a
  // splice (+) and delete (x) control per edge.
  await page.evaluate(() => window.__nfMetro.select({ kind: "line", id: "a" }));
  await expect(page.locator("#prop-kind")).toHaveText("line");
  await expect(page.locator(".prop-edge button.add").first()).toBeVisible();
  await expect(page.locator(".prop-edge button.del").first()).toBeVisible();
  await page.locator(".prop-edge button.add").first().click();
  expect(await getValue()).toContain("node1");
});

const FREE_MAP =
  "%%metro line: a | A | #f00\n" +
  "%%metro line: b | B | #0af\n" +
  "graph LR\n" +
  "  subgraph s1 [One]\n" +
  "    n1[N1]\n" +
  "    n2[N2]\n" +
  "    n3[N3]\n" +
  "    n1 -->|a,b| n2\n" +
  "    n2 -->|a,b| n3\n" +
  "  end\n" +
  "  subgraph s2 [Two]\n" +
  "    n4[N4]\n" +
  "  end\n" +
  "  n3 -->|a,b| n4\n";

const geometry = () => page.evaluate(() => window.__nfMetro.getGeometry());

// setValue re-renders after a debounce, so wait past it for the preview to
// settle before reading geometry or dragging.
async function renderIdle() {
  await page.waitForTimeout(400);
  await page.waitForFunction(
    () => !document.getElementById("preview").classList.contains("rendering"),
  );
}
const edits = () => page.evaluate(() => window.__nfMetro.getEdits());

async function loadFreeMap(map = FREE_MAP) {
  await page.evaluate((m) => {
    window.__nfMetro.setMode("select");
    window.__nfMetro.resetEdits();
    window.__nfMetro.setValue(m);
  }, map);
  await renderIdle();
  await expect
    .poll(async () => Object.keys((await geometry())?.stations || {}).sort())
    .toEqual(["n1", "n2", "n3", "n4"]);
}

async function gesture(g) {
  return page.evaluate((x) => window.__nfMetro.gesture(x), g);
}

test("drawn routes carry stable route ids", async () => {
  await loadFreeMap();
  await expect(
    page.locator('#preview [data-route-id="n1->n2:a"]').first(),
  ).toBeAttached();
});

test("free edit is a mode with its own toolbar", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  await expect(page.locator("#free-edit-bar")).toBeVisible();
  await expect(page.locator("#preview #nfm-overlay")).toBeAttached();
  await page.locator("#btn-edit-help").click();
  await expect(page.locator("#help-body")).toContainText(/drag/i);
  await page.locator("#help-close").click();
  await expect(page.locator("#help-modal")).toBeHidden();
  await page.locator('.mode-btn[data-mode="select"]').click();
  await expect(page.locator("#free-edit-bar")).toBeHidden();
});

test("double-clicking drawn text in free edit renames it in the source", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  await page
    .locator('#preview text.nf-metro-station-label[data-station-id="n1"]')
    .dblclick();
  await page.locator(".inline-text-edit").fill("Retitled");
  await page.keyboard.press("Shift+Enter");
  await page.keyboard.press("Shift+Enter");
  await page.keyboard.type("map");
  await page.keyboard.press("Enter");
  expect(await getValue()).toContain("n1[Retitled\\n\\nmap]");
  await expect(page.locator("#free-edit-bar")).toBeVisible();
  await page.locator('.mode-btn[data-mode="select"]').click();
});

test("only station labels take line breaks when edited on the map", async () => {
  await loadFreeMap();
  await page
    .locator('#preview text.nf-metro-section-label[data-section-id="s1"]')
    .dblclick();
  await page.locator(".inline-text-edit").fill("Top");
  await page.keyboard.press("Shift+Enter");
  await expect(page.locator(".inline-text-edit")).toHaveCount(0);
  expect(await getValue()).toContain("subgraph s1 [Top]");
  expect(await getValue()).not.toContain("\\n");

  await page.locator("#preview text.nf-metro-legend-text").first().dblclick();
  await page.locator(".inline-text-edit").fill("A|B");
  await page.keyboard.press("Enter");
  expect(await getValue()).toContain("%%metro line: a | A B | #f00");
});

test("Enter that confirms an IME composition does not save the edit", async () => {
  await loadFreeMap();
  await page
    .locator('#preview text.nf-metro-station-label[data-station-id="n1"]')
    .dblclick();
  const box = page.locator(".inline-text-edit");
  await box.fill("Composing");
  await box.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  await expect(box).toHaveCount(1);
  await page.keyboard.press("Escape");
  expect(await getValue()).toContain("n1[N1]");
});

test("on-map text edits survive awkward sources", async () => {
  const dbl = (sel, nth = 0) => page.locator(sel).nth(nth).dblclick();
  const station = (id) =>
    `#preview text.nf-metro-station-label[data-station-id="${id}"]`;
  const legend = "#preview text.nf-metro-legend-text";
  const edit = async (text) => {
    await page.locator(".inline-text-edit").fill(text);
    await page.keyboard.press("Enter");
  };

  // A label ending in a bracket keeps it, in the box and in the source.
  await loadFreeMap(FREE_MAP.replace("n1[N1]", "n1[Align (STAR)]"));
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveValue("Align (STAR)");
  await edit("Renamed");
  expect(await getValue()).toContain("n1[Renamed]");

  // A station declared inside an edge line has no line of its own to edit.
  await loadFreeMap(
    FREE_MAP.replace("    n1[N1]\n", "").replace(
      "n1 -->|a,b| n2",
      "n1[N1] -->|a,b| n2",
    ),
  );
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveCount(0);

  // A line name that is only pipes is not written.
  await loadFreeMap();
  await dbl(legend);
  await edit("|");
  expect(await getValue()).toContain("%%metro line: a | A | #f00");

  // Legend text names its line, so a display name two lines share still
  // edits the entry that was double-clicked.
  await loadFreeMap(FREE_MAP.replace("| B |", "| A |"));
  await dbl(legend, 1);
  await edit("Second");
  expect(await getValue()).toContain("%%metro line: a | A | #f00");
  expect(await getValue()).toContain("%%metro line: b | Second | #0af");

  // The last declaration that carries a shape is the one that labels the
  // station, so that is the line edited.
  await loadFreeMap(
    FREE_MAP.replace("    n1[N1]\n", "    n1[First]\n    n1[Second]\n"),
  );
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveValue("Second");
  await edit("Renamed");
  expect(await getValue()).toContain("n1[First]");
  expect(await getValue()).toContain("n1[Renamed]");

  // Brackets typed at the edges of a label stay in it; a bare redeclaration
  // after the labelled one is what labels the station, so it is edited.
  await loadFreeMap(FREE_MAP.replace("n1[N1]", "n1(N1)"));
  await dbl(station("n1"));
  await edit("[x]");
  expect(await getValue()).toContain("n1{[x]}");
  await loadFreeMap(FREE_MAP.replace("    n1[N1]\n", "    n1[N1]\n    n1\n"));
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveValue("n1");
  await edit("X");
  expect(await getValue()).toContain("n1[X]");

  // A one-line label opens a one-line box; a malformed declaration is not
  // offered for editing.
  await loadFreeMap();
  await dbl(station("n1"));
  const height = await page
    .locator(".inline-text-edit")
    .evaluate((e) => e.getBoundingClientRect().height);
  expect(height).toBeLessThan(40);
  await page.keyboard.press("Escape");
  await loadFreeMap(FREE_MAP.replace("n1[N1]", "n1[[N1]"));
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveCount(0);

  // An arrow inside a label is not an edge, so a node named in it is not
  // declared there.
  await loadFreeMap();
  await page.evaluate(
    (m) => window.__nfMetro.setValue(m),
    FREE_MAP.replace("n1[N1]", "n1[N1]\n    x[QC -- n1(v2)]"),
  );
  await expect
    .poll(async () => Object.keys((await geometry())?.stations || {}).length)
    .toBe(5);
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveValue("N1");
  await page.keyboard.press("Escape");

  // A commented-out edge declares nothing, and a line the parser drops is
  // not offered for editing.
  await loadFreeMap(
    FREE_MAP.replace(
      "  end\n  subgraph s2",
      "  end\n%% n1[Old] --> n9\n  subgraph s2",
    ),
  );
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveValue("N1");
  await page.keyboard.press("Escape");
  await loadFreeMap(FREE_MAP.replace("n1[N1]", "n1[N1)"));
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveCount(0);

  // A label may start with a bracket or hold a double dash, and an arrow
  // typed into one is spelled as its symbol.
  await loadFreeMap(FREE_MAP.replace("n1[N1]", "n1[(opt) QC -- trim]"));
  await dbl(station("n1"));
  await expect(page.locator(".inline-text-edit")).toHaveValue(
    "(opt) QC -- trim",
  );
  await edit("BAM --> CRAM");
  expect(await getValue()).toContain("n1[BAM → CRAM]");
  await page.keyboard.press("Escape");
  await page.evaluate(() => window.__nfMetro.setMode("select"));
});

test("each free-edit op moves the drawn geometry without touching the source", async () => {
  await loadFreeMap();
  const source = await getValue();
  const geo = await geometry();
  const box = geo.sections.s1.bbox;
  await gesture({
    op: "section_bbox",
    section: "s1",
    after: { ...box, w: box.w + 60, h: box.h + 40 },
  });
  await expect
    .poll(async () => (await geometry()).sections.s1.bbox.w)
    .toBeCloseTo(box.w + 60);
  const n2 = geo.stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 30],
  });
  await expect
    .poll(async () => (await geometry()).stations.n2.y)
    .toBeCloseTo(n2.y + 30);
  const [portId, port] = Object.entries(geo.ports)[0];
  await gesture({
    op: "move_port",
    port: portId,
    after: [port.x, port.y + 20],
  });
  await expect
    .poll(async () => (await geometry()).ports[portId].y)
    .toBeCloseTo(port.y + 20);
  const route = (await geometry()).routes["n1->n2:a"].points;
  const [x0, y0] = route[0];
  const [x1, y1] = route[route.length - 1];
  const top = Math.min(y0, y1) - 30;
  const bent = [
    [x0, y0],
    [x0 + 12, y0],
    [x0 + 12, top],
    [x1 - 12, top],
    [x1 - 12, y1],
    [x1, y1],
  ];
  await gesture({ op: "route_shape", route: "n1->n2:a", after: bent });
  await expect
    .poll(async () =>
      (await geometry()).routes["n1->n2:a"].points.some(
        (p) => Math.abs(p[1] - top) < 0.5,
      ),
    )
    .toBe(true);
  expect((await edits()).map((e) => e.op).sort()).toEqual([
    "move_port",
    "move_station",
    "route_shape",
    "section_bbox",
  ]);
  expect(await getValue()).toBe(source);
  const d = await page
    .locator('#preview [data-route-id="n1->n2:a"]')
    .first()
    .getAttribute("d");
  expect(d).toBeTruthy();
});

test("repeated drags of one target fold into a single canonical edit", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 10],
  });
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 25],
  });
  let list = await edits();
  expect(list).toHaveLength(1);
  expect(list[0].before).toEqual([n2.x, n2.y]);
  expect(list[0].after).toEqual([n2.x, n2.y + 25]);
  await gesture({ op: "move_station", station: "n2", after: [n2.x, n2.y] });
  list = await edits();
  expect(list).toHaveLength(0);
});

test("bundle lanes flip along the whole run", async () => {
  await loadFreeMap();
  const bundle = (await geometry()).bundles["n1->n2"];
  expect(bundle.lines).toHaveLength(2);
  const flipped = bundle.lines.slice().reverse();
  await gesture({
    op: "bundle_order",
    bundle: "n1->n2",
    after: flipped,
    run: true,
  });
  await expect
    .poll(async () => (await geometry()).bundles["n2->n3"].lines)
    .toEqual(flipped);
  const ops = (await edits()).filter((e) => e.op === "bundle_order");
  expect(ops.length).toBeGreaterThanOrEqual(2);
});

test("free-edit undo, redo and reset restore earlier changesets", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  expect(await edits()).toHaveLength(1);
  await page.evaluate(() => window.__nfMetro.undoEdit());
  await expect.poll(async () => (await edits()).length).toBe(0);
  await page.evaluate(() => window.__nfMetro.redoEdit());
  await expect.poll(async () => (await edits()).length).toBe(1);
  await page.evaluate(() => window.__nfMetro.resetEdits());
  await expect.poll(async () => (await edits()).length).toBe(0);
  await expect
    .poll(async () => (await geometry()).stations.n2.y)
    .toBeCloseTo(n2.y);
});

test("a source change reports edits whose target is gone", async () => {
  await loadFreeMap();
  const n4 = (await geometry()).stations.n4;
  await gesture({
    op: "move_station",
    station: "n4",
    after: [n4.x + 15, n4.y],
  });
  await page.evaluate(
    (m) => window.__nfMetro.setValue(m.replace(/n4/g, "n5")),
    FREE_MAP,
  );
  await expect
    .poll(
      async () =>
        (await page.evaluate(() => window.__nfMetro.getEditReport())).skipped
          .length,
    )
    .toBe(1);
  await expect(page.locator("#free-edit-status")).toContainText(
    /no longer appl/,
  );
  expect(await edits()).toHaveLength(1);
});

test("hand edits on ports survive a section added upstream", async () => {
  await loadFreeMap();
  const port = (await geometry()).ports["s2__entry_left"];
  await gesture({
    op: "move_port",
    port: "s2__entry_left",
    after: [port.x, port.y + 20],
  });
  await expect
    .poll(async () => (await geometry()).ports["s2__entry_left"].y)
    .toBeCloseTo(port.y + 20);
  await page.evaluate(
    (m) =>
      window.__nfMetro.setValue(
        m.replace(
          "graph LR\n",
          "graph LR\n" +
            "  subgraph s0 [Zero]\n" +
            "    n0[N0]\n" +
            "  end\n" +
            "  n0 -->|a,b| n1\n",
        ),
      ),
    FREE_MAP,
  );
  await expect
    .poll(async () => Object.keys((await geometry())?.stations || {}).sort())
    .toEqual(["n0", "n1", "n2", "n3", "n4"]);
  const report = await page.evaluate(() => window.__nfMetro.getEditReport());
  expect(report.skipped).toHaveLength(0);
  const doc = await page.evaluate(() => window.__nfMetro.editsDocument());
  const engineY = doc.baseline.ports["s2__entry_left"].y;
  expect(doc.result.ports["s2__entry_left"].y).toBeCloseTo(engineY + 20);
  expect(await edits()).toHaveLength(1);
});

test("the edits document carries source, baseline and the canonical changeset", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  const doc = await page.evaluate(() => window.__nfMetro.editsDocument());
  expect(doc.format).toBe("nf-metro-edits");
  expect(doc.version).toBe(1);
  expect(doc.source).toBe(FREE_MAP);
  expect(doc.source_sha256).toMatch(/^[0-9a-f]{64}$/);
  expect(doc.edits).toHaveLength(1);
  expect(doc.baseline.stations.n2.y).toBeCloseTo(n2.y);
  expect(doc.result.stations.n2.y).toBeCloseTo(n2.y + 20);
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-edits-download"),
  ]);
  expect(download.suggestedFilename()).toMatch(/\.edits\.json$/);
  await page.locator('.mode-btn[data-mode="select"]').click();
});

test("the source shows the edits line a save would write, read-only", async () => {
  await loadFreeMap();
  await expect(page.locator("#edits-line")).toHaveCount(0);
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  const line = page.locator("#edits-line");
  await expect(line).toHaveText(/^%%metro edits: v1\.[\w-]+$/);
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-save-mmd"),
  ]);
  const saved = fs.readFileSync(await download.path(), "utf8").trimEnd();
  await expect(line).toHaveText(saved.split("\n").pop());
  expect(await page.evaluate(() => window.__nfMetro.getValue())).toBe(FREE_MAP);

  await page.evaluate(() => window.__nfMetro.resetEdits());
  await expect(line).toHaveCount(0);
});

test("a saved .mmd carries its hand edits on its last line and reopens with them", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-save-mmd"),
  ]);
  expect(download.suggestedFilename()).toMatch(/\.mmd$/);
  await expect(page.locator("#btn-save-mmd")).toHaveText("Map + edits");
  const saved = fs.readFileSync(await download.path(), "utf8");
  const lines = saved.trimEnd().split("\n");
  expect(lines[lines.length - 1]).toMatch(/^%%metro edits: v1\.[\w-]+$/);
  expect(lines.slice(0, -2).join("\n") + "\n").toBe(FREE_MAP);

  await page.evaluate(() => window.__nfMetro.resetEdits());
  await expect.poll(async () => (await edits()).length).toBe(0);
  await page.evaluate((m) => window.__nfMetro.setValue(m), saved);
  await expect.poll(async () => (await edits()).length).toBe(1);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).not.toContain(
    "%%metro edits:",
  );
  await expect
    .poll(async () => (await geometry())?.stations.n2.y)
    .toBeCloseTo(n2.y + 20);
  await page.evaluate(() => window.__nfMetro.resetEdits());

  const path = await page.evaluate(() => location.pathname);
  const hash = Buffer.from(saved).toString("base64url");
  await page.goto(`${path}?mode=free-edit#mmd=${hash}`);
  await waitReady(page);
  await expect.poll(async () => (await edits()).length).toBe(1);
  expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe(
    "free-edit",
  );
  await expect
    .poll(async () => (await geometry())?.stations.n2.y)
    .toBeCloseTo(n2.y + 20);
  await page.evaluate(() => {
    window.__nfMetro.resetEdits();
    window.__nfMetro.setMode("select");
    history.replaceState(null, "", location.pathname);
  });
});

test("a map saved with uncompressed edits reopens with them", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-save-mmd-raw"),
  ]);
  const saved = fs.readFileSync(await download.path(), "utf8");
  const line = saved.trimEnd().split("\n").pop();
  expect(line).toMatch(/^%%metro edits: \{/);
  const data = JSON.parse(line.slice(line.indexOf("{")));
  expect(data.version).toBe(1);
  expect(data.edits).toEqual(await edits());

  await page.evaluate(() => window.__nfMetro.resetEdits());
  await page.evaluate((m) => window.__nfMetro.setValue(m), saved);
  await expect.poll(async () => (await edits()).length).toBe(1);
  await expect
    .poll(async () => (await geometry())?.stations.n2.y)
    .toBeCloseTo(n2.y + 20);
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

test("copying the source carries its hand edits", async () => {
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  await page.locator("#btn-copy-source").click();
  await expect
    .poll(() => page.evaluate(() => navigator.clipboard.readText()))
    .toMatch(/\n\n%%metro edits: v1\.[\w-]+\n$/);
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied.startsWith(FREE_MAP.trimEnd())).toBe(true);
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

test("exported SVG draws the hand-edited geometry", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  const markerY = await page.evaluate(
    () =>
      JSON.parse(
        document.querySelector("#diagram-manifest").textContent,
      ).nodes.find((x) => x.id === "n2").y,
  );
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 40],
  });
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    clickMenuItem("btn-svg"),
  ]);
  const svg = fs.readFileSync(await download.path(), "utf8");
  const manifest = JSON.parse(
    svg.match(
      /<metadata id="diagram-manifest"[^>]*><!\[CDATA\[([\s\S]*?)\]\]>/,
    )[1],
  );
  const node = manifest.nodes.find((x) => x.id === "n2");
  expect(node.y).toBeCloseTo(markerY + 40);
});

test("share link round-trips hand edits", async () => {
  await loadFreeMap();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  const url = await page.evaluate(() => window.__nfMetro.shareUrl());
  expect(url).toContain("&edits-gz=");
  expect(url).not.toContain("mode=");
  await page.goto(url.replace(/^https?:\/\/[^/]+/, ""));
  await waitReady(page);
  await expect.poll(async () => (await edits()).length).toBe(1);
  await expect
    .poll(async () => (await geometry())?.stations.n2.y)
    .toBeCloseTo(n2.y + 20);
  await page.evaluate(() => {
    window.__nfMetro.resetEdits();
    history.replaceState(null, "", location.pathname);
  });
});

test("?mode=free-edit opens in free edit, and a free-edit share link carries it", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  const url = await page.evaluate(() => window.__nfMetro.shareUrl());
  expect(new URL(url).searchParams.get("mode")).toBe("free-edit");
  await page.goto(url.replace(/^https?:\/\/[^/]+/, ""));
  await waitReady(page);
  expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe(
    "free-edit",
  );
  await expect(
    page.locator('.mode-btn[data-mode="free-edit"]'),
  ).toHaveAttribute("aria-pressed", "true");
  await page.goto("/harness.html?mode=add-edge");
  await waitReady(page);
  expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe(
    "add-edge",
  );
  await page.goto("/harness.html?mode=nonsense");
  await waitReady(page);
  expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe("select");
  await page.evaluate(() => history.replaceState(null, "", location.pathname));
});

const MOD = process.platform === "darwin" ? "Meta" : "Control";

test("Cmd/Ctrl+Z undoes and redoes a hand edit outside the editor", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 20],
  });
  await expect.poll(async () => (await edits()).length).toBe(1);
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press(`${MOD}+z`);
  await expect.poll(async () => (await edits()).length).toBe(0);
  await page.keyboard.press(`${MOD}+Shift+z`);
  await expect.poll(async () => (await edits()).length).toBe(1);
  expect(await getValue()).toBe(FREE_MAP);
  await page.evaluate(() => {
    window.__nfMetro.resetEdits();
    window.__nfMetro.setMode("select");
  });
});

// Taps the live worker's postMessage for one test: every render's source is
// logged in window.__nfRenderLog, and `failNext` makes the next render fail
// in the worker (non-JSON options). afterEach removes the tap.
async function tapRenders({ failNext = false } = {}) {
  await page.evaluate((fail) => {
    window.__nfRenderLog = [];
    let failing = fail;
    renderWorker.postMessage = function (message) {
      if (message.type === "render") {
        window.__nfRenderLog.push(message.mmd);
        if (failing) {
          failing = false;
          message = { ...message, options: "{not json" };
        }
      }
      return Worker.prototype.postMessage.call(this, message);
    };
  }, failNext);
}

const renderLog = () => page.evaluate(() => window.__nfRenderLog);

// Waits until no render is in flight or queued and the editor's debounced
// change render has run.
async function settleRenders() {
  await page.evaluate(() => window.__nfMetro.settle());
  await page.waitForFunction(() => !renderInFlight && !renderQueued);
}

test.afterEach(async () => {
  await page.evaluate(() => {
    if (
      typeof renderWorker === "object" &&
      Object.hasOwn(renderWorker, "postMessage")
    )
      delete renderWorker.postMessage;
  });
});

test("rapid changes keep one render in flight and end on the latest source", async () => {
  await loadFreeMap();
  await settleRenders();
  await tapRenders();
  const posted = await page.evaluate(() => {
    for (let i = 0; i < 12; i++) {
      window.__nfMetro.setValue(
        `%%metro line: a | A | #f00\ngraph LR\n  burst${i}[Burst${i}] -->|a| tail[Tail]\n`,
      );
      window.__nfMetro.render();
    }
    return window.__nfRenderLog.length;
  });
  expect(posted).toBe(1);
  await expect(page.locator("#preview")).toContainText("Burst11");
  await settleRenders();
  const sent = await renderLog();
  expect(sent.length).toBe(2);
  expect(sent.at(-1)).toContain("burst11");
  await expect(page.locator("#preview")).not.toContainText("Burst10");
});

test("a graphical edit renders once, not again when the editor settles", async () => {
  await loadEditMap();
  await settleRenders();
  await tapRenders();
  await page.evaluate(() =>
    window.__nfMetro.renameStation("n1", "Renamed once"),
  );
  await expect(page.locator("#preview")).toContainText("Renamed once");
  await settleRenders();
  expect((await renderLog()).length).toBe(1);
});

test("a render the worker throws on clears its gestures and offers a retry", async () => {
  await loadFreeMap();
  await settleRenders();
  const n2 = (await geometry()).stations.n2;
  await tapRenders({ failNext: true });
  const settled = page.evaluate(
    (after) =>
      window.__nfMetro.gesture({ op: "move_station", station: "n2", after }),
    [n2.x, n2.y + 40],
  );
  await expect(page.locator("#error")).toContainText("Renderer error");
  await settled;
  await expect(page.locator("#preview")).not.toHaveClass(/rendering/);
  await expect(page.locator("#render-status")).toContainText("Render failed");
  await expect(page.locator("#stale-preview")).toBeVisible();

  await page.locator("#error button", { hasText: "Retry" }).click();
  await expect(page.locator("#error")).toBeHidden();
  await expect(page.locator("#render-status")).toContainText("Rendered");
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 40],
  });
  expect((await edits()).length).toBe(1);
  expect(await page.evaluate(() => window.__nfMetro.undoEdit())).toBe(true);
  await renderIdle();
  expect(await edits()).toEqual([]);
});

test("a newer source queued behind a failed render still renders", async () => {
  await loadEditMap();
  await settleRenders();
  await tapRenders({ failNext: true });
  await page.evaluate(() => {
    window.__nfMetro.render();
    window.__nfMetro.setValue(
      "%%metro line: a | A | #f00\ngraph LR\n  after1[AfterFailure] -->|a| after2[Second]\n",
    );
    window.__nfMetro.render();
  });
  await expect(page.locator("#preview")).toContainText("AfterFailure");
  await settleRenders();
  await expect(page.locator("#error")).toBeHidden();
  expect((await renderLog()).at(-1)).toContain("AfterFailure");
});

// Makes the next render the worker receives come back as a fatal crash, as
// an out-of-memory or wasm trap would; every render posted is logged in
// window.__nfRenderLog. Returns a function that removes the fake.
async function fakeFatalRender() {
  await page.evaluate(() => {
    window.__nfRenderLog = [];
    window.__nfFatalNext = true;
    window.__nfPost = Worker.prototype.postMessage;
    Worker.prototype.postMessage = function (message) {
      if (message.type === "render") {
        window.__nfRenderLog.push(message.mmd);
        if (window.__nfFatalNext) {
          window.__nfFatalNext = false;
          setTimeout(() =>
            this.onmessage({
              data: {
                type: "worker-error",
                operation: "render",
                id: message.id,
                error: "RuntimeError: memory access out of bounds",
                fatal: true,
              },
            }),
          );
          return;
        }
      }
      return window.__nfPost.call(this, message);
    };
  });
  return () =>
    page.evaluate(() => (Worker.prototype.postMessage = window.__nfPost));
}

async function waitForRestart() {
  await page.waitForFunction(
    () =>
      workerReady &&
      document.getElementById("boot").classList.contains("hidden"),
    null,
    { timeout: 160_000 },
  );
}

test("a source that crashes the runtime is not re-rendered by the restart", async () => {
  await loadEditMap();
  await settleRenders();
  const restore = await fakeFatalRender();
  try {
    await page.evaluate(() => window.__nfMetro.render());
    await expect(page.locator("#error")).toContainText("crashed");
    await waitForRestart();
    expect((await renderLog()).length).toBe(1);
    await expect(page.locator("#render-status")).toContainText("Retry");
    await expect(page.locator("#preview")).not.toHaveClass(/rendering/);
    await expect(page.locator("#route-layout")).not.toHaveClass(/active/);
    await page.locator("#error button", { hasText: "Retry" }).click();
    await expect(page.locator("#render-status")).toContainText("Rendered");
    expect((await renderLog()).length).toBe(2);
  } finally {
    await restore();
  }
});

test("a newer source queued behind a crash renders after the restart", async () => {
  await loadEditMap();
  await settleRenders();
  const restore = await fakeFatalRender();
  try {
    await page.evaluate(() => {
      window.__nfMetro.render();
      window.__nfMetro.setValue(
        "%%metro line: a | A | #f00\ngraph LR\n  later1[AfterCrash] -->|a| later2[Next]\n",
      );
      window.__nfMetro.render();
    });
    await expect(page.locator("#error")).toContainText("crashed");
    await waitForRestart();
    await expect(page.locator("#preview")).toContainText("AfterCrash");
    expect((await renderLog()).at(-1)).toContain("AfterCrash");
  } finally {
    await restore();
  }
});

test("Escape closes a dialog without leaving free edit", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  await page.locator("#btn-edit-help").click();
  await expect(page.locator("#help-modal")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator("#help-modal")).toBeHidden();
  expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe(
    "free-edit",
  );
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press("Escape");
  expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe("select");
});

test("a selection carries across switching free edit on and off", async () => {
  await loadFreeMap();
  await page.evaluate(() =>
    window.__nfMetro.select({ kind: "station", id: "n2" }),
  );
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  expect(
    await page.evaluate(() => window.__nfMetro.getFreeSelection()),
  ).toEqual([{ kind: "station", id: "n2" }]);
  await expect(page.locator("#prop-kind")).toHaveText("station");
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  expect(await page.evaluate(() => window.__nfMetro.getSelection())).toEqual({
    kind: "station",
    id: "n2",
  });
  await expect(
    page.locator("#nfm-overlay circle.nfm-h-station.nfm-h-selected"),
  ).toHaveCount(1);
  await page.evaluate(() => window.__nfMetro.select(null));
});

test("clicking an active mode button again returns to select", async () => {
  await loadFreeMap();
  for (const mode of ["add-station", "add-edge", "free-edit"]) {
    const button = page.locator(`.mode-btn[data-mode="${mode}"]`);
    await button.click();
    await expect(button).toHaveAttribute("aria-pressed", "true");
    await button.click();
    expect(await page.evaluate(() => window.__nfMetro.getMode())).toBe(
      "select",
    );
  }
});

test("a half-typed panel value keeps focus across a render", async () => {
  await loadEditMap();
  await page.evaluate(() =>
    window.__nfMetro.select({ kind: "section", id: "s1" }),
  );
  const col = page.locator("#prop-body .prop-grid input").first();
  await col.click();
  await page.keyboard.type("3");
  await page.evaluate(() => window.__nfMetro.render());
  await renderIdle();
  await expect(col).toBeFocused();
  await expect(col).toHaveValue("3");
  expect(await getValue()).not.toContain("%%metro grid: s1");
  await page.keyboard.press("Enter");
  await col.blur();
  await expect.poll(getValue).toContain("%%metro grid: s1 | 3,0");
  await page.evaluate(() => window.__nfMetro.setSectionGrid("s1", null));
});

test("moving a line with its arrow button keeps focus on that line", async () => {
  await loadEditMap();
  await page.evaluate(() => window.__nfMetro.select({ kind: "line", id: "a" }));
  const down = page.locator(
    '#prop-body .lane-row[data-line="a"] button[data-direction="down"]',
  );
  await down.focus();
  await page.keyboard.press("Enter");
  await expect
    .poll(async () => {
      const value = await getValue();
      return value.indexOf("line: b") < value.indexOf("line: a");
    })
    .toBe(true);
  await renderIdle();
  expect(
    await page.evaluate(
      () => document.activeElement.closest(".lane-row")?.dataset.line,
    ),
  ).toBe("a");
  await expect(page.locator("#prop-body .lane-row").first()).toHaveAttribute(
    "data-line",
    "b",
  );
});

test("lane swatches show the colour a theme's palette draws", async () => {
  await loadFreeMap(
    "%%metro theme: london-tube\n" +
      FREE_MAP.replace(/ \| #[0-9a-fA-F]{3,8}/g, ""),
  );
  await page.evaluate(() => window.__nfMetro.select({ kind: "line", id: "b" }));
  const swatches = (list) =>
    page.$$eval(`${list} .lane-row`, (rows) =>
      rows.map((r) => [
        r.dataset.line,
        r.querySelector(".lane-swatch").style.background,
      ]),
    );
  const drawn = () =>
    page.evaluate(() =>
      ["a", "b"].map((id) => [
        id,
        getComputedStyle(
          document.querySelector(`#preview [data-route-id="n1->n2:${id}"]`),
        ).stroke,
      ]),
    );
  const before = await drawn();
  expect(await swatches("#prop-body")).toEqual(before);
  expect(await swatches("#line-order-list")).toEqual(before);

  const flipTheme = () =>
    page.evaluate(() => {
      const root = document.documentElement;
      root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    });
  await flipTheme();
  const after = await drawn();
  expect(after).not.toEqual(before);
  expect(await swatches("#prop-body")).toEqual(after);
  expect(await swatches("#line-order-list")).toEqual(after);
  await flipTheme();
  await page.evaluate(() => window.__nfMetro.select(null));
});

test("reordering lines in Edit rewrites their declarations and restacks bundles", async () => {
  await loadFreeMap();
  const laneY = async (line) =>
    (await geometry()).routes[`n1->n2:${line}`].points[0][1];
  expect(await laneY("a")).toBeLessThan(await laneY("b"));
  await page.evaluate(() => window.__nfMetro.select({ kind: "line", id: "a" }));
  const rows = page.locator("#prop-body .lane-row");
  await expect(rows).toHaveCount(2);
  await expect(page.locator("#prop-body .lane-row.current")).toHaveText(/a/);
  await rows.first().getByRole("button", { name: "↓" }).click();
  const text = await getValue();
  expect(text.indexOf("%%metro line: b")).toBeLessThan(
    text.indexOf("%%metro line: a"),
  );
  await expect
    .poll(async () => (await laneY("b")) < (await laneY("a")))
    .toBe(true);
  await expect(
    page.locator("#line-order-list .lane-row").first(),
  ).toHaveAttribute("data-line", "b");
  await page.evaluate(() => {
    window.__nfMetro.select(null);
    document.activeElement?.blur();
  });
  await page.keyboard.press(`${MOD}+z`);
  expect(await getValue()).toBe(FREE_MAP);
});

test("full window covers the page, follows the URL, and Escape leaves it", async () => {
  await loadFreeMap();
  const isFull = () =>
    page.evaluate(() =>
      document.documentElement.classList.contains("nfm-full"),
    );
  await page.locator("#btn-full-window").click();
  expect(await isFull()).toBe(true);
  expect(new URL(page.url()).searchParams.get("full")).toBe("1");
  await expect(page.locator("#btn-full-window")).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press("Escape");
  expect(await isFull()).toBe(false);
  expect(new URL(page.url()).searchParams.has("full")).toBe(false);
  const url = new URL(page.url());
  url.searchParams.set("full", "1");
  await page.goto(url.pathname + url.search + url.hash);
  await waitReady(page);
  expect(await isFull()).toBe(true);
  await page.locator("#btn-full-window").click();
  expect(await isFull()).toBe(false);
});

test("the engine layout view hides hand edits without dropping them", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  const shownY = () =>
    page.evaluate(
      () =>
        JSON.parse(
          document.querySelector("#diagram-manifest").textContent,
        ).nodes.find((x) => x.id === "n2").y,
    );
  const engineY = await shownY();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 40],
  });
  await expect.poll(shownY).toBeCloseTo(engineY + 40);
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press("e");
  await expect(page.locator("#btn-engine-view")).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect.poll(shownY).toBeCloseTo(engineY);
  await expect(page.locator("#nfm-overlay")).toHaveCount(0);
  expect(await edits()).toHaveLength(1);
  await page.locator("#btn-engine-view").click();
  await expect.poll(shownY).toBeCloseTo(engineY + 40);
  await page.keyboard.press("e");
  await expect.poll(shownY).toBeCloseTo(engineY);
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  await expect.poll(shownY).toBeCloseTo(engineY + 40);
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

// The preview's map-to-screen x mapping: screen x of map x `v`, and the
// screen pixels per map unit.
async function previewScale() {
  return page.evaluate(() => {
    const svg = document.querySelector("#preview svg");
    const r = svg.getBoundingClientRect();
    const vb = svg.viewBox.baseVal;
    return {
      left: r.x - vb.x * (r.width / vb.width),
      scale: r.width / vb.width,
    };
  });
}

// Drag a section's east border to screen x `toX`. The grab sits near the
// edge's top because the port on the edge midpoint takes a drag there.
async function dragEastEdge(id, toX, { alt = false } = {}) {
  const handle = page.locator(
    `#nfm-overlay rect.nfm-h-edge[data-id="${id}"][data-edge="e"]`,
  );
  await handle.scrollIntoViewIfNeeded();
  const hb = await handle.boundingBox();
  const x = hb.x + hb.width / 2;
  const y = hb.y + hb.height * 0.15;
  await page.mouse.move(x, y);
  if (alt) await page.keyboard.down("Alt");
  await page.mouse.down();
  await page.mouse.move((x + toX(x)) / 2, y, { steps: 5 });
  await page.mouse.move(toX(x), y, { steps: 5 });
  await page.mouse.up();
  if (alt) await page.keyboard.up("Alt");
}

test("dragging a section border in free edit resizes it at any zoom", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  await page.locator("#zoom-in").click();
  await page.locator("#zoom-in").click();
  const before = (await geometry()).sections.s1.bbox;
  const { scale } = await previewScale();
  // Alt lifts the snap, so the box grows by the exact drag distance.
  await dragEastEdge("s1", (x) => x + 40 * scale, { alt: true });
  await expect
    .poll(async () => (await geometry()).sections.s1.bbox.w)
    .toBeCloseTo(before.w + 40, 0);
  await page.locator("#zoom-fit").click();
  await page.locator('.mode-btn[data-mode="select"]').click();
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

test("dragging the legend's edge wider flows its entries into one row", async () => {
  await loadFreeMap(
    FREE_MAP.replace("A | #f00", "Alignment of the reads | #f00")
      .replace("B | #0af", "Base quality recalibration | #0af")
      .replace(
        "graph LR",
        "%%metro marker_legend: circle, open | Optional step\n" +
          "%%metro legend_layout: horizontal\ngraph LR",
      ),
  );
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  const textRows = () =>
    page.evaluate(
      () =>
        new Set(
          [...document.querySelectorAll('#preview [class*="legend-text"]')].map(
            (t) => t.getAttribute("y"),
          ),
        ).size,
    );
  expect(await textRows()).toBeGreaterThan(1);
  await page.locator('#nfm-overlay [data-h="legend"]').click();
  const handle = page.locator(
    '#nfm-overlay [data-h="legend-resize"][data-edge="e"]',
  );
  // Two more entries' width (about 520 map units) must fit in the pane.
  const pane = await page.locator("#preview").boundingBox();
  let hb = await handle.boundingBox();
  while (hb.x + 600 * (await previewScale()).scale > pane.x + pane.width) {
    await page.locator("#zoom-out").click();
    hb = await handle.boundingBox();
  }
  const x = hb.x + hb.width / 2;
  const y = hb.y + hb.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 600 * (await previewScale()).scale, y, {
    steps: 10,
  });
  await page.mouse.up();
  await expect.poll(textRows).toBe(1);
  const [edit] = await edits();
  expect(edit.op).toBe("legend_size");
  expect(edit.after[1]).toBeNull();
  await page.locator("#zoom-fit").click();
  await page.locator('.mode-btn[data-mode="select"]').click();
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

test("a resized section edge meets another section's edge off its snap grid", async () => {
  await loadFreeMap(
    FREE_MAP.replace("graph LR", "%%metro grid: s2 | 0,1\ngraph LR"),
  );
  const s1 = (await geometry()).sections.s1.bbox;
  await gesture({
    op: "section_bbox",
    section: "s1",
    after: { ...s1, w: s1.w + 13 },
  });
  const target = s1.x + s1.w + 13;
  await expect
    .poll(async () => (await geometry()).sections.s1.bbox.w)
    .toBeCloseTo(s1.w + 13);
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  const s2 = (await geometry()).sections.s2.bbox;
  const { left, scale } = await previewScale();
  // Every snapped landing of s2's edge must sit beyond the 6 screen px lock
  // reach of the target, or locking from the snap alone would pass.
  const step = (await geometry()).pitch.x / 2;
  const off = (((target - (s2.x + s2.w)) % step) + step) % step;
  expect(Math.min(off, step - off) * scale).toBeGreaterThan(6);
  await dragEastEdge("s2", () => left + target * scale);
  await expect
    .poll(async () => {
      const b = (await geometry()).sections.s2.bbox;
      return b.x + b.w;
    })
    .toBeCloseTo(target, 1);
  await page.locator('.mode-btn[data-mode="select"]').click();
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

const GRID_MAP =
  "%%metro line: a | A | #f00\n" +
  "graph LR\n" +
  "  subgraph s1 [One]\n    n1[N1]\n  end\n" +
  "  subgraph s2 [Two]\n    n2[N2]\n  end\n" +
  "  subgraph s3 [Three]\n    n3[N3]\n  end\n" +
  "  n1 -->|a| n2\n  n2 -->|a| n3\n";

async function loadGridMap() {
  await page.evaluate((m) => {
    window.__nfMetro.setMode("select");
    window.__nfMetro.resetEdits();
    window.__nfMetro.setValue(m);
  }, GRID_MAP);
  await renderIdle();
  await expect
    .poll(async () => Object.keys((await geometry())?.sections || {}).sort())
    .toEqual(["s1", "s2", "s3"]);
}

test("dragging a section to an empty grid cell writes one grid directive", async () => {
  await loadGridMap();
  const grid = (await geometry()).sections.s3.grid;
  await page.evaluate(
    ([col, row]) => window.__nfMetro.dragSectionToCell("s3", col, row),
    [grid.col, grid.row + 1],
  );
  const text = await getValue();
  expect(text.match(/%%metro grid:/g)).toHaveLength(1);
  expect(text).toContain(`%%metro grid: s3 | ${grid.col},${grid.row + 1}`);
  await expect
    .poll(async () => (await geometry()).sections.s3.grid.row)
    .toBe(grid.row + 1);
  await page.evaluate(() =>
    window.__nfMetro.setValue(window.__nfMetro.getValue()),
  );
});

test("dropping a section on an occupied cell pushes the occupant down a row", async () => {
  await loadGridMap();
  const b = (await geometry()).sections.s2.grid;
  await page.evaluate(
    ([col, row]) => window.__nfMetro.dragSectionToCell("s1", col, row),
    [b.col, b.row],
  );
  const text = await getValue();
  expect(text).toContain(`%%metro grid: s1 | ${b.col},${b.row}`);
  expect(text).toContain(`%%metro grid: s2 | ${b.col},${b.row + 1}`);
});

test("a span drag writes row and column spans, and undo removes it", async () => {
  await loadGridMap();
  const g = (await geometry()).sections.s1.grid;
  await page.evaluate(() => window.__nfMetro.setSectionSpan("s1", 2, 1));
  expect(await getValue()).toContain(
    `%%metro grid: s1 | ${g.col},${g.row},2,1`,
  );
  await page.locator(".CodeMirror").click();
  await page.keyboard.press(
    process.platform === "darwin" ? "Meta+Z" : "Control+Z",
  );
  expect(await getValue()).not.toContain("grid: s1");
});

test("a real pointer drag of a section moves it to another cell", async () => {
  await loadGridMap();
  const geo = await geometry();
  const target = geo.sections.s3.grid;
  const box = page.locator('#preview rect[data-section-id="s1"]').first();
  const from = await box.boundingBox();
  const to = await page
    .locator('#preview rect[data-section-id="s3"]')
    .first()
    .boundingBox();
  await page.mouse.move(from.x + 2, from.y + from.height / 2);
  await page.mouse.down();
  await page.mouse.move(from.x + 30, from.y + from.height / 2, { steps: 4 });
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, {
    steps: 8,
  });
  await page.mouse.up();
  await expect
    .poll(getValue)
    .toContain(`%%metro grid: s1 | ${target.col},${target.row}`);
});

test("a plain click on a section selects it without writing a directive", async () => {
  await loadGridMap();
  const box = await page
    .locator('#preview rect[data-section-id="s2"]')
    .first()
    .boundingBox();
  await page.mouse.click(box.x + box.width / 2, box.y + 6);
  await expect(page.locator("#prop-kind")).toHaveText("section");
  expect(await getValue()).not.toContain("%%metro grid:");
});

test("rendering runs off the main browser thread", async () => {
  const elapsed = await page.evaluate(async () => {
    const started = performance.now();
    window.__nfMetro.render();
    await new Promise((resolve) => setTimeout(resolve, 0));
    return performance.now() - started;
  });
  expect(elapsed).toBeLessThan(100);
});

test("the example picker exposes a curated set", async () => {
  const options = page.locator("#example-select option");
  await expect.poll(async () => options.count()).toBeGreaterThan(2);
  expect(await options.count()).toBeLessThanOrEqual(12);
});

test("opening a metro source file replaces the document", async () => {
  const source =
    "%%metro title: Opened File\n%%metro line: a | A | #f00\n" +
    "graph LR\n  one[One] -->|a| two[Two]\n";
  await page.locator("#file-open").setInputFiles({
    name: "opened.mmd",
    mimeType: "text/plain",
    buffer: Buffer.from(source),
  });
  await expect
    .poll(() => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("Opened File");
  await expect(
    page.locator('#preview [data-station-id="one"]').first(),
  ).toBeVisible();
});

test("a local draft survives a page reload", async () => {
  const source =
    "%%metro title: Recovered Draft\n%%metro line: a | A | #f00\n" +
    "graph LR\n  saved[Saved] -->|a| restored[Restored]\n";
  await page.evaluate((value) => window.__nfMetro.setValue(value), source);
  await expect
    .poll(() =>
      page.evaluate(
        () => localStorage.getItem("nf-metro-playground-draft-v2") || "",
      ),
    )
    .toContain("Recovered Draft");
  await page.evaluate(() => history.replaceState(null, "", location.pathname));
  await page.reload();
  await waitReady(page);
  await expect
    .poll(() => page.evaluate(() => window.__nfMetro.getValue()))
    .toContain("Recovered Draft");
  await expect(
    page.locator('#preview [data-station-id="saved"]').first(),
  ).toBeVisible();
});

function linkHash(source) {
  return `mmd=${Buffer.from(source).toString("base64url")}`;
}

async function saveDraftNow(source) {
  await page.evaluate((value) => window.__nfMetro.setValue(value), source);
  await expect
    .poll(() =>
      page.evaluate(
        () => localStorage.getItem("nf-metro-playground-draft-v2") || "",
      ),
    )
    .toContain(source.match(/title: (.*)/)[1]);
}

const recentTitles = () =>
  page.evaluate(() =>
    [...document.querySelectorAll("#recent-select option")].map(
      (o) => o.textContent,
    ),
  );

test("opening a #mmd= link keeps the draft it replaces in Recent maps", async () => {
  await saveDraftNow(
    "%%metro title: Draft Before Link\n%%metro line: a | A | #f00\n" +
      "graph LR\n  before[Before] -->|a| link[Link]\n",
  );
  const linked =
    "%%metro title: Opened From Link\n%%metro line: a | A | #0f0\n" +
    "graph LR\n  opened[Opened] -->|a| map[Map]\n";
  await page.goto(`/harness.html?fresh=1#${linkHash(linked)}`);
  await waitReady(page);
  await expect
    .poll(() => page.evaluate(() => window.__nfMetro.getValue()))
    .toBe(linked);
  expect(await recentTitles()).toContain("Draft Before Link");
  await expect(
    page.locator('#preview [data-station-id="opened"]').first(),
  ).toBeVisible();
});

test("a link opened in a tab already on the playground keeps the draft", async () => {
  await saveDraftNow(
    "%%metro title: Draft Before Hashchange\n%%metro line: a | A | #f00\n" +
      "graph LR\n  kept[Kept] -->|a| draft[Draft]\n",
  );
  const linked =
    "%%metro title: Arrived By Hashchange\n%%metro line: a | A | #00f\n" +
    "graph LR\n  arrived[Arrived] -->|a| here[Here]\n";
  await page.evaluate((hash) => (location.hash = hash), linkHash(linked));
  await expect
    .poll(() => page.evaluate(() => window.__nfMetro.getValue()))
    .toBe(linked);
  expect(await recentTitles()).toContain("Draft Before Hashchange");
  expect(await page.evaluate(() => location.hash)).toBe("");
});

test("a draft's hand edits come back with it from Recent maps", async () => {
  await page.evaluate(
    (m) => window.__nfMetro.setValue(`%%metro title: Edited Draft\n${m}`),
    FREE_MAP,
  );
  await settleRenders();
  const n2 = (await geometry()).stations.n2;
  await gesture({
    op: "move_station",
    station: "n2",
    after: [n2.x, n2.y + 40],
  });
  expect((await edits()).length).toBe(1);
  const linked =
    "%%metro title: Replaces The Edited Draft\n%%metro line: a | A | #00f\n" +
    "graph LR\n  x1[X1] -->|a| x2[X2]\n";
  await page.evaluate((hash) => (location.hash = hash), linkHash(linked));
  await expect.poll(getValue).toBe(linked);
  expect(await edits()).toEqual([]);
  await page.locator("#recent-select").selectOption({ label: "Edited Draft" });
  await expect.poll(getValue).toContain("Edited Draft");
  await settleRenders();
  expect((await edits()).length).toBe(1);
  expect((await geometry()).stations.n2.y).toBeCloseTo(n2.y + 40);
  await page.evaluate(() => window.__nfMetro.resetEdits());
});

test("a malformed link reports itself and still starts the playground", async () => {
  await saveDraftNow(
    "%%metro title: Draft Under Bad Link\n%%metro line: a | A | #f00\n" +
      "graph LR\n  safe[Safe] -->|a| sound[Sound]\n",
  );
  await page.goto("/harness.html?fresh=2#mmd-gz=%E0%A4%A&edits-gz=%");
  await expect(page.locator("#toast")).toContainText("couldn't be read");
  await waitReady(page);
  expect(await page.evaluate(() => window.__nfMetro.getValue())).toContain(
    "Draft Under Bad Link",
  );
  await expect(
    page.locator('#preview [data-station-id="safe"]').first(),
  ).toBeVisible();
});

test("replaced documents remain available as recent maps", async () => {
  await page.evaluate(() => document.getElementById("btn-new").click());
  await expect
    .poll(async () => page.locator("#recent-select option").count())
    .toBeGreaterThan(1);
});

test("source completion exposes directives and graph snippets", async () => {
  await page.evaluate(() => window.__nfMetro.complete());
  await expect(page.locator(".CodeMirror-hints")).toBeVisible();
  await expect(page.locator(".CodeMirror-hint").first()).toContainText("metro");
  await page.keyboard.press("Escape");
});

test("the command palette filters and runs keyboard-first actions", async () => {
  await page.keyboard.press("Control+k");
  await expect(page.locator("#command-modal")).toBeVisible();
  await page.locator("#command-search").fill("layout settings");
  await expect(page.locator(".command-item")).toHaveCount(1);
  await page.keyboard.press("Enter");
  await expect(page.locator("#command-modal")).toBeHidden();
});

test("dialogs close with Escape and return focus to what opened them", async () => {
  await loadEditMap();
  for (const [opener, dialog] of [
    ["#btn-report", "#report-modal"],
    ["#btn-convert", "#convert-modal"],
    ["#btn-edit-help", "#help-modal"],
    ["#btn-commands", "#command-modal"],
  ]) {
    await page.locator(opener).focus();
    await page.keyboard.press("Enter");
    await expect(page.locator(dialog)).toBeVisible();
    expect(
      await page.evaluate(
        (d) => document.querySelector(d).contains(document.activeElement),
        dialog,
      ),
    ).toBe(true);
    await page.keyboard.press("Escape");
    await expect(page.locator(dialog)).toBeHidden();
    await expect(page.locator(opener)).toBeFocused();
  }
});

test("the logo dialog returns focus to the panel button that opened it", async () => {
  await loadEditMap();
  await page.locator("#btn-logo").click();
  const opener = page.locator("#prop-logo-file");
  await opener.focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#logo-modal")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator("#logo-modal")).toBeHidden();
  await expect(opener).toBeFocused();
  await page.evaluate(() => window.__nfMetro.setMode("select"));
});

test("the legend and logo panels write the legend and logo directives", async () => {
  await page.evaluate((png) => {
    window.__nfMetro.setMode("select");
    window.__nfMetro.setValue(
      `%%metro logo: data:image/png;base64,${png}\n%%metro line: a | A | #f00\n%%metro line: b | B | #0af\ngraph LR\n  n1[N1] -->|a,b| n2[N2]\n`,
    );
  }, TINY_PNG_BASE64);
  await renderIdle();
  const row = (label) =>
    page.locator("#prop-body .prop-row", { hasText: label });

  await page.locator("#btn-logo").click();
  await expect(page.locator("#prop-kind")).toHaveText("legend");
  await row("Logo side").locator("select").selectOption("top");
  await expect.poll(getValue).toContain("%%metro legend_logo: top");
  await row("Entries").locator("select").selectOption("horizontal");
  await expect.poll(getValue).toContain("%%metro legend_layout: horizontal");
  await row("Align").locator("select").selectOption("between");
  await expect.poll(getValue).toContain("%%metro legend_align: between");

  await page.getByLabel("Include logo").uncheck();
  await expect.poll(getValue).toContain("%%metro logo_position: title");
  await renderIdle();
  await expect(row("Logo side")).toHaveCount(0);

  await page.evaluate(() => window.__nfMetro.setMode("select"));
  await page.locator("#btn-logo").click();
  await expect(page.locator("#prop-kind")).toHaveText("logo");
  await row("Place").locator("select").selectOption("br");
  await expect.poll(getValue).toContain("%%metro logo_position: br");
  await renderIdle();
  await page.getByRole("button", { name: "Put back in the legend" }).click();
  await expect.poll(getValue).not.toContain("logo_position");
  await page.evaluate(() => window.__nfMetro.setMode("select"));
});

test("the welcome dialog closes with Escape and stays dismissed", async () => {
  await page.evaluate(() => {
    localStorage.removeItem("nf-metro-playground-welcome-v1");
    showWelcomeIfNeeded();
  });
  await expect(page.locator("#welcome-modal")).toBeVisible();
  await expect(page.locator("#welcome-import")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator("#welcome-modal")).toBeHidden();
  // A dialog's close event fires in a later task than it hides.
  await expect
    .poll(() =>
      page.evaluate(() =>
        localStorage.getItem("nf-metro-playground-welcome-v1"),
      ),
    )
    .toBe("seen");
});

test("the line picker works from the keyboard", async () => {
  await loadEditMap();
  await page.locator('.mode-btn[data-mode="add-edge"]').click();
  await page.locator('#preview [data-station-id="n1"]').first().click();
  await page.locator('#preview [data-station-id="n3"]').first().click();
  await expect(page.locator("#line-picker")).toBeVisible();
  await expect(page.locator("#line-picker button").first()).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(page.locator("#line-picker button").nth(1)).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#line-picker")).toBeHidden();
  await expect.poll(getValue).toContain("n1 -->|b| n3");
  await page.keyboard.press("Escape");
});

test("a station or section can be selected from the keyboard", async () => {
  await loadEditMap();
  await page.locator("#btn-commands").focus();
  await page.keyboard.press("Enter");
  await page.keyboard.type("Two");
  await expect(
    page.locator("#command-list .command-item").first(),
  ).toContainText("Two (s2)");
  await page.keyboard.press("Enter");
  await expect(page.locator("#command-modal")).toBeHidden();
  await expect(page.locator("#prop-kind")).toHaveText("section");
  await expect(page.locator("#prop-body")).toContainText("id: s2");
  await expect(page.locator("#prop-body input").first()).toBeFocused();

  await page.keyboard.press("Control+k");
  await page.keyboard.type("N1");
  await page.keyboard.press("Enter");
  await expect(page.locator("#prop-kind")).toHaveText("station");
  await expect(page.locator("#prop-body input").first()).toHaveValue("N1");
  await expect(page.locator("#prop-body input").first()).toBeFocused();
  await page.evaluate(() => window.__nfMetro.select(null));
});

test("the playground runs under its Content Security Policy", async () => {
  await expect(
    page.locator('meta[http-equiv="Content-Security-Policy"]'),
  ).toHaveCount(1);
  const violations = await page.evaluate(() => window.__nfCspViolations || []);
  expect(violations).toEqual([]);
});

test("toasts are announced as status messages", async () => {
  await expect(page.locator("#toast")).toHaveAttribute("role", "status");
});

async function axeViolations() {
  const results = await new AxeBuilder({ page })
    .include(".nfm-playground")
    .exclude("#preview")
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();
  return results.violations.map(
    (v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`,
  );
}

test("the playground and its dialogs pass axe's WCAG A and AA checks", async () => {
  await loadEditMap();
  for (const theme of ["light", "dark"]) {
    await page.evaluate(
      (t) => (document.documentElement.dataset.theme = t),
      theme,
    );
    expect(await axeViolations()).toEqual([]);
    await page.locator("#btn-report").click();
    await expect(page.locator("#report-modal")).toBeVisible();
    expect(await axeViolations()).toEqual([]);
    await page.keyboard.press("Escape");
    await page.locator("#btn-map-settings").click();
    expect(await axeViolations()).toEqual([]);
    await closeMapSettings();
  }
});

test("a dialog opened from the command palette returns focus to Commands", async () => {
  await page.locator("#btn-commands").focus();
  await page.keyboard.press("Enter");
  await page.keyboard.type("Import a Nextflow");
  await page.keyboard.press("Enter");
  await expect(page.locator("#convert-modal")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator("#convert-modal")).toBeHidden();
  await expect(page.locator("#btn-commands")).toBeFocused();
});

test("booting the renderer asks nothing of PyPI", async () => {
  expect(pypiRequests).toEqual([]);
});

test("mobile switches between full-height source and preview views", async () => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('.mobile-view[data-view="source"]').click();
  await expect(page.locator("#editor-pane")).toBeVisible();
  await expect(page.locator("#preview-pane")).toBeHidden();
  await page.locator('.mobile-view[data-view="preview"]').click();
  await expect(page.locator("#editor-pane")).toBeHidden();
  await expect(page.locator("#preview-pane")).toBeVisible();
  const sizes = await page.evaluate(() => [
    innerWidth,
    document.body.scrollWidth,
  ]);
  expect(sizes[1]).toBeLessThanOrEqual(sizes[0]);
  await page.setViewportSize({ width: 1280, height: 720 });
});

test("a text box is placed, typed on the canvas, styled and deleted", async () => {
  await loadEditMap();
  await page.locator("#btn-add-text").click();
  const box = await page.locator("#preview svg").first().boundingBox();
  const x = box.x + box.width * 0.2;
  const y = box.y + box.height * 0.85;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 120, y, { steps: 5 });
  await page.mouse.up();

  const area = page.locator(".nfm-inline-text");
  await expect(area).toBeFocused();
  await page.keyboard.type("Hello <map>");
  await page.keyboard.press("Escape");
  await expect(area).toHaveCount(0);
  await expect
    .poll(getValue)
    .toMatch(/%%metro text: text1 \| [\d.,-]+ \| Hello <map>\n/);
  await renderIdle();
  await expect(page.locator('#preview [data-text-id="text1"]')).toContainText(
    "<map>",
  );

  await expect(page.locator("#prop-kind")).toHaveText("text");
  await page.locator("#prop-body .prop-bold").click();
  await expect
    .poll(getValue)
    .toMatch(/%%metro text: text1 \| [\d.,-]+ bold \|/);

  await page.getByRole("button", { name: "Delete text" }).click();
  await expect.poll(getValue).not.toContain("%%metro text:");
});

const TEXT_MAP =
  "%%metro line: a | A | #f00\n" +
  "%%metro text: t1 | 20,20,140 size=18 | Hello text\n" +
  "graph LR\n" +
  "  subgraph s1 [One]\n" +
  "    n1[N1] -->|a| n2[N2]\n" +
  "  end\n";

async function loadTextMap(mode = "select", map = TEXT_MAP) {
  await page.evaluate(
    ([m, source]) => {
      window.__nfMetro.setMode("select");
      window.__nfMetro.resetEdits();
      window.__nfMetro.setValue(source);
      window.__nfMetro.setMode(m);
    },
    [mode, map],
  );
  await renderIdle();
}

test("double-clicking a text box opens its editor, in both modes", async () => {
  for (const mode of ["select", "free-edit"]) {
    await loadTextMap(mode);
    const glyph = await page
      .locator('#preview [data-text-id="t1"] text')
      .first()
      .boundingBox();
    await page.mouse.dblclick(
      glyph.x + glyph.width / 2,
      glyph.y + glyph.height / 2,
    );
    await expect(page.locator(".nfm-inline-text")).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.locator(".nfm-inline-text")).toHaveCount(0);
  }
});

test("an unselected text box lets clicks through to a station under it", async () => {
  const over = TEXT_MAP.replace("20,20,140", "0,0,2000")
    .replace("size=18", "size=30")
    .replace("Hello text", "Hi");
  await loadTextMap("select", over);
  const n1 = page.locator(
    '#preview text.nf-metro-station-label[data-station-id="n1"]',
  );
  const box = await n1.boundingBox();
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  expect(await page.evaluate(() => window.__nfMetro.getSelection()?.id)).toBe(
    "n1",
  );
});

test("text box controls: dark colour needs a colour, buttons keep Enter", async () => {
  await loadTextMap();
  await page.locator('#preview [data-text-id="t1"] text').first().click();
  await expect(page.locator("#prop-kind")).toHaveText("text");
  await expect(
    page.locator('#prop-body input[type="color"]').nth(1),
  ).toBeDisabled();
  await page.locator("#prop-body .prop-bold").focus();
  await page.keyboard.press("Enter");
  await expect(page.locator(".nfm-inline-text")).toHaveCount(0);
});

test("undoing a text change does not reach into a different map", async () => {
  await loadTextMap("free-edit");
  const glyph = await page
    .locator('#preview [data-text-id="t1"] text')
    .first()
    .boundingBox();
  await page.mouse.click(glyph.x + glyph.width / 2, glyph.y + glyph.height / 2);
  await page.keyboard.press("ArrowRight");
  await expect.poll(getValue).toContain("21,20");
  const other = TEXT_MAP.replace("Hello text", "Another map");
  await page.evaluate((m) => window.__nfMetro.setValue(m), other);
  await renderIdle();
  await page.evaluate(() => window.__nfMetro.undoEdit());
  await renderIdle();
  expect(await getValue()).toBe(other);
});

test("pressing another text box closes the open editor; empty text removes a box", async () => {
  const two = TEXT_MAP.replace(
    "Hello text\n",
    "Hello text\n%%metro text: t2 | 200,20,100 size=18 | Second\n",
  );
  const glyphOf = async (id) =>
    page.locator(`#preview [data-text-id="${id}"] text`).first().boundingBox();
  await loadTextMap("select", two);
  const first = await glyphOf("t1");
  await page.mouse.dblclick(
    first.x + first.width / 2,
    first.y + first.height / 2,
  );
  await expect(page.locator(".nfm-inline-text")).toBeFocused();
  const second = await glyphOf("t2");
  await page.mouse.click(
    second.x + second.width / 2,
    second.y + second.height / 2,
  );
  await expect(page.locator(".nfm-inline-text")).toHaveCount(0);
  await expect(page.locator("#prop-body")).toContainText("id: t2");

  await page.mouse.dblclick(
    second.x + second.width / 2,
    second.y + second.height / 2,
  );
  await page.locator(".nfm-inline-text").fill("");
  await page.keyboard.press("Escape");
  await expect.poll(getValue).not.toContain("t2 |");
  expect(await getValue()).toContain("t1 |");
});

test("clearing a text box's text is one undo step, from the map or the panel", async () => {
  const glyphOf = async () =>
    page.locator('#preview [data-text-id="t1"] text').first().boundingBox();
  for (const mode of ["select", "free-edit"]) {
    await loadTextMap(mode);
    const g = await glyphOf();
    await page.mouse.dblclick(g.x + g.width / 2, g.y + g.height / 2);
    await page.locator(".nfm-inline-text").fill("");
    await page.keyboard.press("Escape");
    await expect.poll(getValue).not.toContain("t1 |");
    await page.keyboard.press("ControlOrMeta+z");
    await renderIdle();
    expect(await getValue()).toContain("| Hello text");
  }

  await loadTextMap("select");
  const g = await glyphOf();
  await page.mouse.click(g.x + g.width / 2, g.y + g.height / 2);
  await page.locator(".prop-text").fill("");
  await page.locator(".prop-text").blur();
  await expect.poll(getValue).not.toContain("t1 |");
});

test("text size is capped, a rejected option is not carried, a blank position is ignored", async () => {
  await loadTextMap("select", TEXT_MAP.replace("size=18", "size=600"));
  const g = await page
    .locator('#preview [data-text-id="t1"] text')
    .first()
    .boundingBox();
  await page.mouse.click(g.x + g.width / 2, g.y + g.height / 2);
  const size = page.locator("#prop-body input[type=number]").first();
  await size.fill("900");
  await size.blur();
  await expect.poll(getValue).toContain("size=500");
  expect(await getValue()).not.toContain("size=600");

  const x = page.locator("#prop-body .prop-grid-dense input").first();
  await x.fill("");
  await x.blur();
  expect(await getValue()).toContain("20,20,140");

  // A blank field returns to what it showed, not to what the panel first built.
  await page.keyboard.press("ArrowRight");
  await expect.poll(getValue).toContain("21,20");
  await expect(x).toHaveValue("21");
  await x.focus();
  await x.fill("");
  await x.blur();
  await expect(x).toHaveValue("21");
});

test("an on-map rename in free edit undoes and redoes, unless the source changed since", async () => {
  await loadFreeMap();
  await page.locator('.mode-btn[data-mode="free-edit"]').click();
  await page
    .locator('#preview text.nf-metro-station-label[data-station-id="n1"]')
    .dblclick();
  await page.locator(".inline-text-edit").fill("Renamed");
  await page.keyboard.press("Enter");
  await expect.poll(getValue).toContain("n1[Renamed]");
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press("ControlOrMeta+z");
  await expect.poll(getValue).toContain("n1[N1]");
  await page.keyboard.press("ControlOrMeta+Shift+z");
  await expect.poll(getValue).toContain("n1[Renamed]");

  await page.keyboard.press("ControlOrMeta+z");
  await expect.poll(getValue).toContain("n1[N1]");
  await page.evaluate(() =>
    window.__nfMetro.setValue(window.__nfMetro.getValue() + "\n"),
  );
  await page.keyboard.press("ControlOrMeta+Shift+z");
  await expect.poll(getValue).toContain("n1[N1]");
  await page.evaluate(() => window.__nfMetro.setMode("select"));
});

test("lines the parser drops declare nothing; the palette shows an inline label", async () => {
  await loadFreeMap();
  await page.evaluate(
    (m) => window.__nfMetro.setValue(m),
    FREE_MAP.replace(
      "    n1 -->|a,b| n2\n",
      "    n1 -->|a,b| n2\n    n1 -->|a| n3[Dropped] -->|a| n2\n    n1-1 -->|a| n2[Dropped]\n    n1 -->|a| n5[T [x]]\n    n1 -.->|a| n2[Dropped]\n",
    ).replace("    n4[N4]\n", "    n4[N4]\n    n3 -->|a| n4[Late]\n"),
  );
  await renderIdle();
  await page.locator("#preview text.nf-metro-station-label").first().waitFor();
  await page.keyboard.press("Control+k");
  await page.locator("#command-search").fill("Late");
  await expect(page.locator(".command-item")).toContainText(["Late (n4)"]);
  await page.keyboard.press("Escape");
  await page.keyboard.press("Control+k");
  await page.locator("#command-search").fill("T [x]");
  await expect(page.locator(".command-item")).toContainText(["T [x] (n5)"]);
  await page.keyboard.press("Escape");
  await page
    .locator('#preview text.nf-metro-station-label[data-station-id="n3"]')
    .dblclick();
  await expect(page.locator(".inline-text-edit")).toHaveValue("N3");
  await page.keyboard.press("Escape");
  await page
    .locator('#preview text.nf-metro-station-label[data-station-id="n2"]')
    .dblclick();
  await expect(page.locator(".inline-text-edit")).toHaveValue("N2");
  await page.keyboard.press("Escape");
});
