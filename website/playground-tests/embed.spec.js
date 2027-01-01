const { test, expect } = require("@playwright/test");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

// The embeddable page inside a host page on the same origin. The runtime is
// the one a host would serve, loaded from Pyodide's CDN to keep this small.
test.describe.configure({ mode: "serial" });

const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/";
const PYODIDE_WHEELS = [
  "networkx-3.6.1-py3-none-any.whl",
  "pillow-12.2.0-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
  "pyyaml-6.0.3-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
];
const PLAYGROUND = path.join(__dirname, "..", "public", "playground");
const TYPES = { ".html": "text/html", ".js": "text/javascript" };
const HOST_PAGE = `<!doctype html><title>Host</title>
<iframe src="embed/index.html" style="width:100%;height:800px"></iframe>
<script>
  window.messages = [];
  const frame = document.querySelector("iframe");
  window.say = (m) => frame.contentWindow.postMessage(m, location.origin);
  addEventListener("message", (e) => messages.push(e.data));
</script>`;

const MAP = `%%metro title: Small
%%metro line: main | Main | #4f7cff
%%metro process: trim | ^TRIM$
%%metro process: align | ^ALIGN$
graph LR
    subgraph prep [Preparation]
        fastqc[FASTQC]
        trim[TRIM]
        fastqc -->|main| trim
    end
    subgraph map [Mapping]
        align[ALIGN]
    end
    trim -->|main| align
`;

let page;
let server;
let folder;

test.beforeAll(async ({ browser }) => {
  folder = fs.mkdtempSync(path.join(os.tmpdir(), "nfm-embed-"));
  const { default: buildEmbed } = await import("../scripts/build-embed.mjs");
  await buildEmbed(path.join(folder, "embed"));
  fs.writeFileSync(path.join(folder, "index.html"), HOST_PAGE);
  fs.cpSync(
    path.join(PLAYGROUND, "wheels"),
    path.join(folder, "embed", "wheels"),
    { recursive: true },
  );
  const { wheel, pinned } = JSON.parse(
    fs.readFileSync(path.join(PLAYGROUND, "wheels", "index.json")),
  );
  fs.writeFileSync(
    path.join(folder, "embed", "runtime.json"),
    JSON.stringify({
      pyodide: PYODIDE,
      wheels: [
        ...[wheel, ...pinned].map((name) => `wheels/${name}`),
        ...PYODIDE_WHEELS.map((name) => PYODIDE + name),
      ],
    }),
  );
  fs.writeFileSync(path.join(folder, "embed", "host.css"), "");
  server = http.createServer((req, res) => {
    const name = req.url === "/" ? "index.html" : req.url.slice(1);
    const file = path.join(folder, decodeURIComponent(name.split("?")[0]));
    if (!fs.existsSync(file)) return res.writeHead(404).end();
    const type = { ...TYPES, ".css": "text/css" }[path.extname(file)];
    res.writeHead(200, { "content-type": type || "application/octet-stream" });
    fs.createReadStream(file).pipe(res);
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  page = await browser.newPage();
  page.on("request", (r) => requests.push(r.url()));
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
});

test.afterAll(async () => {
  await page?.close();
  server?.close();
  fs.rmSync(folder, { recursive: true, force: true });
});

const requests = [];
const embed = () => page.frameLocator("iframe");
const messages = (type) =>
  page.evaluate((t) => window.messages.filter((m) => m.type === t), type);
const say = (message) => page.evaluate((m) => window.say(m), message);
const clear = () => page.evaluate(() => void (window.messages.length = 0));

async function open(source, options = {}) {
  await clear();
  await say({ type: "load", source, ...options });
  await expect.poll(async () => (await messages("drawing")).length).toBe(1);
  return (await messages("drawing"))[0];
}

// Applies host edits and returns the source and drawing they lead to.
async function edit(...edits) {
  await clear();
  await say({ type: "edit", edits });
  await expect.poll(async () => (await messages("drawing")).length).toBe(1);
  const changes = await messages("change");
  const [drawing] = await messages("drawing");
  expect(changes).toHaveLength(1);
  expect(drawing.source).toBe(changes[0].source);
  return drawing;
}

test("it waits for a map, draws it, and changes nothing by opening it", async () => {
  await expect.poll(async () => (await messages("ready")).length).toBe(1);
  const drawing = await open(MAP);
  expect(drawing.error).toBeNull();
  expect(drawing.source).toBe(MAP);
  expect(drawing.svg).toContain('data-station-id="align"');
  expect(await messages("change")).toEqual([]);
});

test("only the map and its edit tools show", async () => {
  await expect(embed().locator("#preview svg")).toBeVisible();
  await expect(embed().locator(".edit-toolbar")).toBeVisible();
  for (const id of ["editor-pane", "btn-show-source", "btn-full-window"])
    await expect(embed().locator(`#${id}`)).toBeHidden();
  await expect(embed().locator(".app-command-bar")).toBeHidden();
  await expect(embed().locator("#welcome-modal")).toBeHidden();
});

test("the map shows in a narrow pane too", async () => {
  const before = page.viewportSize();
  await page.setViewportSize({ width: 480, height: before.height });
  await expect(embed().locator("#preview svg")).toBeInViewport();
  await expect(embed().locator(".edit-toolbar")).toBeInViewport();
  await page.setViewportSize(before);
});

test("nothing is stored in the browser and no service worker starts", async () => {
  const stored = await page.evaluate(() => Object.keys(localStorage));
  expect(stored).toEqual([]);
  const workers = await page.evaluate(
    async () => (await navigator.serviceWorker.getRegistrations()).length,
  );
  expect(workers).toBe(0);
  expect(requests.filter((url) => url.includes("cdnjs"))).toEqual([]);
});

test("the host adds a station between its neighbours, linked to its process", async () => {
  await open(MAP);
  const { source, svg } = await edit({
    op: "add-station",
    label: "SORT_BAM",
    section: "map",
    pattern: "^SORT_BAM$",
    from: ["align"],
  });
  expect(source).toContain("        sort_bam[SORT_BAM]\n");
  expect(source).toContain("align -->|main| sort_bam");
  expect(source).toContain("%%metro process: sort_bam | ^SORT_BAM$\ngraph LR");
  expect(svg).toContain('data-station-id="sort_bam"');
});

test("deleting a station joins its neighbours and drops its links", async () => {
  await open(MAP);
  const { source } = await edit({ op: "delete-station", station: "trim" });
  expect(source).not.toMatch(/\btrim\b/);
  expect(source).toContain("fastqc -->|main| align");
  expect(source).toContain("%%metro process: align | ^ALIGN$");
});

test("the host links, unlinks and ignores processes in one change", async () => {
  await open(MAP);
  const { source } = await edit(
    { op: "link", station: "fastqc", pattern: "^FASTQC$" },
    { op: "unlink", station: "trim" },
    { op: "ignore", pattern: "^DUMPVERSIONS$" },
  );
  expect(source).toContain("%%metro process: fastqc | ^FASTQC$");
  expect(source).not.toContain("%%metro process: trim");
  expect(source).toContain("%%metro process_ignore: ^DUMPVERSIONS$");
});

test("hand edits travel in the file, and reopening it is not a change", async () => {
  await open(MAP);
  await clear();
  await page.frames()[1].evaluate(() =>
    window.__nfMetro.gesture({
      op: "move_section",
      section: "map",
      after: [0, 40],
    }),
  );
  await expect.poll(async () => (await messages("drawing")).length).toBe(1);
  const [{ source, svg }] = await messages("drawing");
  expect(source).toMatch(/\n%%metro edits: v1\.\S+\n$/);
  const again = await open(source);
  expect(again.source).toBe(source);
  expect(again.svg).toBe(svg);
  expect(await messages("change")).toEqual([]);
});

test("a map's own line endings are kept", async () => {
  const windows = MAP.replace(/\n/g, "\r\n");
  await open(windows);
  const { source } = await edit({ op: "ignore", pattern: "^X$" });
  expect(source.replace(/\r\n/g, "")).not.toContain("\n");
  expect(source).toContain("\r\n");
});

test("undo and redo are the host's", async () => {
  await open(MAP);
  await clear();
  await embed().locator("#btn-map-settings").focus();
  await page.keyboard.press("Control+z");
  await page.keyboard.press("Control+Shift+z");
  await expect.poll(async () => (await messages("undo")).length).toBe(1);
  await expect.poll(async () => (await messages("redo")).length).toBe(1);
});

test("a change reaches the host before an undo, or leaving the map", async () => {
  const order = async (then) => {
    await open(MAP);
    await clear();
    // Sent well within the pause that gathers quick changes into one.
    await page.frames()[1].evaluate((next) => {
      editor.replaceRange("%% note\n", { line: 0, ch: 0 });
      if (next === "undo") undoAny();
      else window.dispatchEvent(new Event("blur"));
      setTimeout(() => parent.postMessage({ type: "later" }, "*"), 60);
    }, then);
    await expect.poll(async () => (await messages("later")).length).toBe(1);
    const types = await page.evaluate(() => messages.map((m) => m.type));
    return types.filter((type) => !["drawing", "busy"].includes(type));
  };
  expect(await order("undo")).toEqual(["change", "undo", "later"]);
  expect(await order("blur")).toEqual(["change", "later"]);
});

test("a move still being drawn reaches the host before an undo, or leaving the map", async () => {
  const order = async (then, gesture) => {
    await open(MAP);
    await clear();
    await page.frames()[1].evaluate(
      ([next, op]) => {
        sendGesture(op);
        if (next === "undo") undoAny();
        else window.dispatchEvent(new Event("blur"));
      },
      [then, gesture],
    );
    await expect
      .poll(async () => (await messages("busy")).map((m) => m.busy))
      .toEqual([true, false]);
    await expect.poll(async () => (await messages("drawing")).length).toBe(1);
    if (then === "undo")
      await expect.poll(async () => (await messages("undo")).length).toBe(1);
    const types = await page.evaluate(() => messages.map((m) => m.type));
    return types.filter((type) => type !== "drawing");
  };
  const nudge = await page
    .frames()[1]
    .evaluate(() => moveGestures([{ kind: "station", id: "align" }], 0, 40));
  expect(await order("undo", nudge.gestures)).toEqual([
    "busy",
    "change",
    "busy",
    "undo",
  ]);
  expect(await order("blur", nudge.gestures)).toEqual([
    "busy",
    "change",
    "busy",
  ]);
  // One the renderer drops is no change, and the host isn't left waiting.
  const none = { ...nudge.gestures[0], station: "gone" };
  expect(await order("blur", none)).toEqual(["busy", "busy"]);
});

test("turning a section is one change, and loading another direction is none", async () => {
  const turned = MAP.replace(
    "subgraph prep [Preparation]\n",
    (line) => `${line}        %%metro direction: TB\n`,
  );
  await open(MAP);
  for (const source of [turned, MAP]) {
    await open(source);
    await page.waitForTimeout(1500);
    expect(await messages("change")).toEqual([]);
  }
  await clear();
  await page.frames()[1].evaluate(() => setSectionDirection("prep", "TB"));
  await expect.poll(async () => (await messages("drawing")).length).toBe(1);
  await page.waitForTimeout(1500);
  const changes = await messages("change");
  expect(changes).toHaveLength(1);
  expect(changes[0].source).toContain("%%metro direction: TB");
  expect((await messages("drawing"))[0].source).toBe(changes[0].source);
});

test("the drawing does not depend on the host's theme", async () => {
  await say({ type: "theme", theme: "dark" });
  const dark = await open(MAP);
  await say({ type: "theme", theme: "light" });
  const light = await open(MAP);
  expect(light.svg).toBe(dark.svg);
});

test("a map that cannot be drawn says why", async () => {
  const drawing = await open("graph LR\n    a[A] --> b[B]\n");
  expect(drawing.svg).toBeNull();
  expect(drawing.error).toContain("no metro line");
});

test("a logo with no image is named, and one the host sends is used", async () => {
  const withLogo = `%%metro logo: logo.png\n${MAP}`;
  expect((await open(withLogo)).missingLogos).toEqual(["logo.png"]);
  const png =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";
  const drawing = await open(withLogo, { files: { "logo.png": png } });
  expect(drawing.missingLogos).toEqual([]);
});

test("a read-only map cannot be changed", async () => {
  await open(MAP, { readOnly: true });
  await clear();
  await expect(embed().locator(".preview-control-rail")).toBeHidden();
  await say({
    type: "edit",
    edits: [{ op: "delete-station", station: "trim" }],
  });
  await embed()
    .locator('[data-station-id="trim"]')
    .first()
    .dblclick({ force: true });
  await expect(embed().locator("#prop-panel")).toBeHidden();
  await page.waitForTimeout(500);
  expect(await messages("change")).toEqual([]);
});

test("a renderer that cannot start is reported", async () => {
  const runtime = path.join(folder, "embed", "runtime.json");
  const good = fs.readFileSync(runtime);
  fs.writeFileSync(runtime, JSON.stringify({ pyodide: "none/", wheels: [] }));
  await page.reload();
  await expect.poll(async () => (await messages("failed")).length).toBe(1);
  expect((await messages("failed"))[0].error).toContain("failed to start");
  fs.writeFileSync(runtime, good);
});
