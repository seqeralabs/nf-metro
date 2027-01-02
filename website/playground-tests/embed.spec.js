const { test, expect } = require("@playwright/test");
const { execFileSync } = require("child_process");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

// The embeddable page inside a host page on the same origin, which also
// serves the runtime: Pyodide's files are passed through from its CDN.
test.describe.configure({ mode: "serial" });

const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/";
const PYODIDE_WHEELS = [
  "networkx-3.6.1-py3-none-any.whl",
  "pillow-12.2.0-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
  "pyyaml-6.0.3-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
];
const PLAYGROUND = path.join(__dirname, "..", "public", "playground");
const TYPES = {
  ".html": "text/html",
  ".js": "text/javascript",
  ".mjs": "text/javascript",
  ".css": "text/css",
  ".json": "application/json",
  ".wasm": "application/wasm",
};
const upstream = new Map();
function fromPyodide(file) {
  if (!upstream.has(file))
    upstream.set(
      file,
      fetch(PYODIDE + file).then(async (response) => ({
        status: response.status,
        body: Buffer.from(await response.arrayBuffer()),
      })),
    );
  return upstream.get(file);
}
const HOST_PAGE = `<!doctype html><title>Host</title>
<iframe src="embed/index.html" style="width:100%;height:800px"></iframe>
<script>
  window.messages = [];
  const frame = document.querySelector("iframe");
  window.say = (m) => frame.contentWindow.postMessage(m, location.origin);
  addEventListener("message", (e) => messages.push(e.data));
  // Moves a station of the map shown, by hand.
  window.nudge = (id) => {
    const editor = frame.contentWindow;
    const moved = editor.moveGestures([{ kind: "station", id }], 0, 40);
    editor.sendGesture(moved.gestures);
  };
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
      pyodide: "../pyodide/",
      wheels: [
        ...[wheel, ...pinned].map((name) => `wheels/${name}`),
        ...PYODIDE_WHEELS.map((name) => `../pyodide/${name}`),
      ],
    }),
  );
  fs.writeFileSync(path.join(folder, "embed", "host.css"), "");
  server = http.createServer(async (req, res) => {
    const name = decodeURIComponent(
      req.url === "/" ? "index.html" : req.url.slice(1).split("?")[0],
    );
    const type = TYPES[path.extname(name)] || "application/octet-stream";
    if (name.startsWith("pyodide/")) {
      const { status, body } = await fromPyodide(name.slice(8));
      return res.writeHead(status, { "content-type": type }).end(body);
    }
    const file = path.join(folder, name);
    if (!fs.existsSync(file)) return res.writeHead(404).end();
    res.writeHead(200, { "content-type": type });
    fs.createReadStream(file).pipe(res);
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  page = await browser.newPage();
  page.on("request", (r) => requests.push(r.url()));
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  await page.addInitScript(() => {
    window.violations = [];
    addEventListener("securitypolicyviolation", (event) =>
      window.violations.push(event.violatedDirective),
    );
  });
  await page.goto(`http://127.0.0.1:${server.address().port}/`);
});

test.afterAll(async () => {
  await page?.close();
  server?.close();
  fs.rmSync(folder, { recursive: true, force: true });
});

const requests = [];
const pageErrors = [];
const embed = () => page.frameLocator("iframe");
const messages = (type) =>
  page.evaluate((t) => window.messages.filter((m) => m.type === t), type);
const say = (message) => page.evaluate((m) => window.say(m), message);
// Sends messages without waiting between them.
const sayAll = (...queued) =>
  page.evaluate((all) => all.forEach((m) => window.say(m)), queued);
const moveMapSection = () =>
  inEditor(() =>
    window.__nfMetro.gesture({
      op: "move_section",
      section: "map",
      after: [0, 40],
    }),
  );
// Holds back the answer to the next thing the editor asks of its worker.
const delayNextWorkerCall = () =>
  inEditor(() => {
    const call = window.workerCall;
    window.workerCall = async (...args) => {
      window.workerCall = call;
      await new Promise((done) => setTimeout(done, 1500));
      return call(...args);
    };
  });
// *map* with a text box on it.
const noted = (map, id = "note") =>
  map.replace("\n%%metro line", `\n%%metro text: ${id} | 20,20 | hello$&`);
const clear = () => page.evaluate(() => void (window.messages.length = 0));
const inEditor = (fn, arg) => page.frames()[1].evaluate(fn, arg);
const count = async (type) => (await messages(type)).length;
const sent = (type) => expect.poll(() => count(type)).toBe(1);
const drawn = () => sent("drawing");

async function open(source, options = {}) {
  await clear();
  await say({ type: "load", source, ...options });
  await drawn();
  return (await messages("drawing"))[0];
}

// Applies host edits and returns the source and drawing they lead to.
async function edit(...edits) {
  await clear();
  await say({ type: "edit", edits });
  await drawn();
  const changes = await messages("change");
  const [drawing] = await messages("drawing");
  expect(changes).toHaveLength(1);
  expect(drawing.source).toBe(changes[0].source);
  return drawing;
}

test("it waits for a map, draws it, and changes nothing by opening it", async () => {
  await sent("ready");
  const drawing = await open(MAP);
  expect(drawing.load).toBe(1);
  expect(drawing.error).toBeNull();
  expect(drawing.source).toBe(MAP);
  expect(drawing.svg).toContain('data-station-id="align"');
  expect(await messages("change")).toEqual([]);
});

test("the page's own policy allows nothing from elsewhere", async () => {
  const meta = await inEditor(
    () =>
      document.querySelector('meta[http-equiv="Content-Security-Policy"]')
        ?.content,
  );
  expect(meta).toContain("default-src 'self'");
  expect(meta).not.toMatch(/https?:|unsafe-eval/);
  expect(await inEditor(() => window.violations)).toEqual([]);
  const origin = new URL(page.url()).origin;
  expect(
    requests.filter((url) => /^https?:/.test(url) && !url.startsWith(origin)),
  ).toEqual([]);
  await inEditor(() => fetch("https://example.invalid/").catch(() => {}));
  await expect
    .poll(() => inEditor(() => window.violations))
    .toEqual(["connect-src"]);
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
  await moveMapSection();
  await drawn();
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
  await sent("undo");
  await sent("redo");
});

test("a change reaches the host before an undo, or leaving the map", async () => {
  const order = async (then) => {
    await open(MAP);
    await clear();
    // Sent well within the pause that gathers quick changes into one.
    await inEditor((next) => {
      editor.replaceRange("%% note\n", { line: 0, ch: 0 });
      if (next === "undo") undoAny();
      else window.dispatchEvent(new Event("blur"));
      setTimeout(() => parent.postMessage({ type: "later" }, "*"), 60);
    }, then);
    await sent("later");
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
    await inEditor(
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
    await drawn();
    if (then === "undo") await sent("undo");
    const types = await page.evaluate(() => messages.map((m) => m.type));
    return types.filter((type) => type !== "drawing");
  };
  const nudge = await inEditor(() =>
    moveGestures([{ kind: "station", id: "align" }], 0, 40),
  );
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
  await inEditor(() => setSectionDirection("prep", "TB"));
  await drawn();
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
  // The next map brings its own images, or none.
  expect((await open(withLogo)).missingLogos).toEqual(["logo.png"]);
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

// Drags a file over the map and lets go; true where the browser would be left
// to open it itself.
const dropFile = (text) =>
  inEditor((content) => {
    const data = new DataTransfer();
    data.items.add(new File([content], "other.mmd"));
    return ["dragenter", "dragover", "drop"]
      .map((type) =>
        document.getElementById("drop-target").dispatchEvent(
          new DragEvent(type, {
            dataTransfer: data,
            bubbles: true,
            cancelable: true,
          }),
        ),
      )
      .some(Boolean);
  }, text);

test("a file dropped on a read-only map is refused", async () => {
  await open(MAP, { readOnly: true });
  await clear();
  expect(await dropFile(MAP.replace("title: Small", "title: Dropped"))).toBe(
    false,
  );
  await expect(embed().locator("#drop-invitation")).toBeHidden();
  await page.waitForTimeout(1500);
  expect(await page.evaluate(() => window.messages)).toEqual([]);
  expect(await inEditor(() => editor.getValue())).toBe(MAP);
});

test("a read-only map asks for no undo or redo", async () => {
  await open(MAP, { readOnly: true });
  await clear();
  await embed()
    .locator("#preview")
    .click({ position: { x: 5, y: 5 } });
  expect(await inEditor(() => document.hasFocus())).toBe(true);
  await page.keyboard.press("Control+z");
  await page.keyboard.press("Control+Shift+z");
  await page.waitForTimeout(500);
  expect(await page.evaluate(() => window.messages)).toEqual([]);
});

test("a move being drawn does not follow the host to another map", async () => {
  const other = MAP.replace("title: Small", "title: Other");
  const clean = await open(other);
  // The second time round, the next map's hand edits take longer to read than
  // the move takes to draw.
  for (const slow of [false, true]) {
    await open(MAP);
    await clear();
    await page.evaluate(
      ([next, delayed]) => {
        const editorWindow = document.querySelector("iframe").contentWindow;
        if (delayed) {
          const read = editorWindow.decodeEmbeddedEdits;
          editorWindow.decodeEmbeddedEdits = async () => {
            editorWindow.decodeEmbeddedEdits = read;
            await new Promise((done) => setTimeout(done, 2000));
            return [];
          };
        }
        window.nudge("align");
        window.say({ type: "load", source: next });
      },
      [slow ? `${other}\n%%metro edits: v1.delayed\n` : other, slow],
    );
    await drawn();
    await page.waitForTimeout(1500);
    expect(await messages("change")).toEqual([]);
    expect((await messages("drawing"))[0].svg).toBe(clean.svg);
    expect(await inEditor(() => freeEdits)).toEqual([]);
  }
});

// MAP saved with a hand move, as the editor writes it.
async function handEdited() {
  await open(MAP);
  await clear();
  await moveMapSection();
  await drawn();
  return (await messages("change"))[0].source;
}

// Makes a map's hand edits slow to read, so that what is sent straight after a
// load arrives while it is loading.
const readSlowly = () =>
  inEditor(() => {
    const read = window.decodeEmbeddedEdits;
    window.readNormally = () => (window.decodeEmbeddedEdits = read);
    window.decodeEmbeddedEdits = async (payload) => {
      await new Promise((done) => setTimeout(done, 300));
      return read(payload);
    };
  });
const readNormally = () => inEditor(() => window.readNormally());

// Sends messages without waiting between them, and waits for the drawing.
async function sendAtOnce(...queued) {
  await clear();
  await sayAll(...queued);
  await drawn();
  await page.waitForTimeout(1000);
}
const load = (source, options = {}) => ({ type: "load", source, ...options });
const ignoreLate = {
  type: "edit",
  edits: [{ op: "ignore", pattern: "^LATE$" }],
};
const busyStates = async () => (await messages("busy")).map((m) => m.busy);
// Busy states and changes, in the order the host got them.
const busyAndChanges = () =>
  page.evaluate(() =>
    window.messages
      .filter((m) => m.type === "busy" || m.type === "change")
      .map((m) => (m.type === "busy" ? m.busy : m.type)),
  );

// The one change and drawing an edit sent behind a load leads to.
async function onlyChange() {
  const changes = await messages("change");
  expect(changes).toHaveLength(1);
  expect(changes[0].source).toContain("%%metro process_ignore: ^LATE$");
  expect((await messages("drawing"))[0].source).toBe(changes[0].source);
  return changes[0].source;
}

test("every load is answered with a busy under its number", async () => {
  const { load: first } = await open(MAP);
  await clear();
  await sayAll(load(MAP), load(MAP));
  await drawn();
  const busy = await messages("busy");
  expect(busy.map((m) => [m.busy, m.load - first])).toEqual([
    [false, 1],
    [false, 2],
  ]);
});

test("an edit sent with a load applies to that load's map", async () => {
  const edited = await handEdited();
  const handEdits = edited.match(/^%%metro edits:.*$/m)[0];
  const old = "%%metro line: a | A | #ff0000\ngraph LR\n    x[X] -->|a| y[Y]\n";
  await readSlowly();
  await open(old);
  await sendAtOnce(load(edited), ignoreLate);
  let source = await onlyChange();
  expect(source).toContain("title: Small");
  expect(source).toContain(handEdits);
  expect(await busyAndChanges()).toEqual([false, true, "change", false]);

  // The same, while a move on the map it replaces is being drawn.
  await open(old);
  await clear();
  await page.evaluate(
    (queued) => {
      const editorWindow = document.querySelector("iframe").contentWindow;
      window.nudge("x");
      queued.forEach((m) => window.say(m));
    },
    [load(edited), ignoreLate],
  );
  await drawn();
  await page.waitForTimeout(1000);
  source = await onlyChange();
  expect(source).toContain("title: Small");
  expect(source).toContain(handEdits);
  expect((await busyAndChanges()).slice(-2)).toEqual(["change", false]);
  await readNormally();
});

test("a queued edit that comes to nothing leaves the editor idle", async () => {
  const edited = await handEdited();
  await readSlowly();
  for (const queued of [
    { type: "edit", edits: [{ op: "unknown" }] },
    { type: "edit", edits: [{ op: "unlink", station: "fastqc" }] },
  ]) {
    await sendAtOnce(load(edited), queued);
    expect(await busyAndChanges()).toEqual([false, true, false]);
  }
  await readNormally();
});

test("an edit waits for every load ahead of it", async () => {
  const edited = await handEdited();
  const second = edited.replace("title: Small", "title: Second");
  const old = await open(MAP.replace("title: Small", "title: Old"));
  await readSlowly();
  await sendAtOnce(load(edited), load(second), ignoreLate);
  expect(await onlyChange()).toContain("title: Second");
  expect(await busyStates()).toEqual([false, false, true, false]);
  const numbers = [
    ...(await messages("change")),
    ...(await messages("drawing")),
  ].map((m) => m.load);
  expect(new Set(numbers)).toEqual(new Set([old.load + 2]));

  // A change already being made when a later load arrives is numbered again
  // for an edit waiting on that load.
  await sendAtOnce(load(edited), ignoreLate, load(second), ignoreLate);
  const busy = await messages("busy");
  expect(busy.map((m) => [m.busy, m.load - old.load])).toEqual([
    [false, 3],
    [true, 3],
    [true, 4],
    [false, 4],
  ]);
  await readNormally();
});

test("a load that fails holds nothing up", async () => {
  const unreadable = "%%metro edits: v2.x";
  await open(MAP);
  await readSlowly();
  await sendAtOnce(load(`${MAP}\n${unreadable}\n`), ignoreLate);
  expect(await onlyChange()).toContain(unreadable);
  await readNormally();

  await inEditor(() => {
    const set = window.setLogoFiles;
    window.setLogoFiles = () => {
      window.setLogoFiles = set;
      throw new Error("injected");
    };
  });
  await sendAtOnce(load(MAP), load(NEXT), ignoreLate);
  expect(await onlyChange()).toContain("title: Next");

  // A load that is no map at all is counted like any other.
  const before = await open(MAP);
  await say({ type: "load" });
  expect((await open(NEXT)).load).toBe(before.load + 2);
});

test("whether a map is read-only is settled before the edit behind it", async () => {
  const edited = await handEdited();
  await open(MAP);
  await readSlowly();
  await sendAtOnce(load(edited, { readOnly: true }), {
    type: "edit",
    edits: [{ op: "delete-station", station: "trim" }],
  });
  expect(await messages("change")).toEqual([]);
  expect(await inEditor(() => editor.getValue())).toContain("trim[TRIM]");
  expect(await busyStates()).toEqual([false, true, false]);

  await sendAtOnce(load(edited), ignoreLate);
  await onlyChange();
  await readNormally();
});

test("a load discards an edit's change that has not been sent", async () => {
  // With hand edits, writing the change takes a round trip to the renderer.
  const edited = await handEdited();
  await open(edited);
  await clear();
  await sayAll(ignoreLate, load(NEXT));
  await expect.poll(drawnSource).toBe(NEXT);
  await page.waitForTimeout(1500);
  expect(await messages("change")).toEqual([]);
  expect((await busyStates()).at(-1)).toBe(false);
});

test("a selection sent with a load is of that load's map", async () => {
  const next = MAP.replace(
    "        align[ALIGN]\n",
    "$&        sort[SORT]\n",
  ).replace("trim -->|main| align\n", "$&    align -->|main| sort\n");
  await open(MAP);
  await clear();
  // A move on the map being replaced is drawn after the load arrives.
  await page.evaluate(
    (queued) => {
      const editorWindow = document.querySelector("iframe").contentWindow;
      window.nudge("align");
      queued.forEach((m) => window.say(m));
    },
    [load(next), { type: "select", station: "sort" }],
  );
  await drawn();
  expect(await inEditor(() => selection)).toEqual({
    kind: "station",
    id: "sort",
  });
  await expect(embed().locator("#prop-panel")).toBeVisible();
});

const NEXT = MAP.replace("title: Small", "title: Next");
const drawnSource = async () => (await messages("drawing")).at(-1)?.source;

// Loads another map over something half done on the one shown.
async function loadOver(next = NEXT) {
  await clear();
  await say(load(next));
  await expect.poll(drawnSource).toBe(next);
}

// Nothing reached the map loaded over it.
async function expectUntouched(next = NEXT) {
  await page.waitForTimeout(1500);
  expect(await inEditor(() => [editor.getValue(), freeEdits])).toEqual([
    next,
    [],
  ]);
  expect(await messages("change")).toEqual([]);
}

const node = (id) => embed().locator(`#preview [data-station-id="${id}"]`);

// Presses on an element and drags down from it, without letting go.
async function startDragging(locator, position) {
  const box = await locator.first().boundingBox();
  const x = box.x + (position?.x ?? box.width / 2);
  const y = box.y + (position?.y ?? box.height / 2);
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x, y + 60, { steps: 4 });
  await page.mouse.move(x, y + 160, { steps: 4 });
}

for (const [what, mode, grab] of [
  ["station", "free-edit", () => [node("align")]],
  [
    "section",
    "select",
    () => [
      embed().locator('#preview rect[data-section-id="map"]'),
      { x: 8, y: 8 },
    ],
  ],
]) {
  test(`a ${what} being dragged when another map loads is let go`, async () => {
    await open(MAP);
    await inEditor((next) => setMode(next), mode);
    await startDragging(...grab());
    expect(await inEditor(() => dragState?.moved)).toBe(true);
    await loadOver();
    expect(
      await inEditor(() => [
        dragState,
        document.querySelector("#nfm-ghost"),
        document.getElementById("preview").hasPointerCapture(1),
      ]),
    ).toEqual([null, null, false]);
    await page.mouse.up();
    await expectUntouched();
    await inEditor(() => setMode("select"));
  });
}

// Holds the next renders back from the renderer.
const delayRenders = (times) =>
  inEditor((left) => {
    const worker = renderWorker;
    const post = worker.postMessage.bind(worker);
    worker.postMessage = (message) => {
      if (message.type !== "render") return post(message);
      if (--left === 0) worker.postMessage = post;
      setTimeout(() => post(message), 2000);
    };
  }, times);

for (const behind of [false, true]) {
  const when = behind ? ", behind one of its own" : "";
  test(`the old picture takes no edits while the next map is drawn${when}`, async () => {
    await open(MAP);
    await inEditor(() => setMode("free-edit"));
    await delayRenders(behind ? 2 : 1);
    if (behind) await inEditor(() => doRender());
    const before = await inEditor(() => renderInFlight);
    await clear();
    await say(load(NEXT));
    await expect
      .poll(() => inEditor((id) => renderInFlight > id, before))
      .toBe(true);
    await startDragging(node("align"));
    await page.mouse.up();
    await expect.poll(drawnSource).toBe(NEXT);
    await expectUntouched();
    await inEditor(() => setMode("select"));
  });
}

test("a rename under way when another map loads is dropped", async () => {
  await open(MAP);
  await embed().locator('#preview text[data-station-id="align"]').dblclick();
  await embed().locator(".inline-text-edit").fill("RENAMED");
  await loadOver();
  await expect(embed().locator(".inline-text-edit")).toHaveCount(0);
  await page.keyboard.press("Enter");
  await expectUntouched();
});

test("text being typed on the map when another loads stays off it", async () => {
  await open(noted(MAP));
  await embed().locator('#preview [data-text-id="note"]').first().dblclick();
  await embed().locator("textarea.nfm-inline-text").pressSequentially("typed");
  await loadOver(noted(NEXT));
  await expectUntouched(noted(NEXT));

  // A box just placed opens its editor once it is drawn.
  await open(MAP);
  await clear();
  const next = noted(NEXT, "text1");
  await page.evaluate((source) => {
    document.querySelector("iframe").contentWindow.addText(20, 20, 100);
    window.say({ type: "load", source });
  }, next);
  await expect.poll(drawnSource).toBe(next);
  await expect(embed().locator("textarea.nfm-inline-text")).toHaveCount(0);
});

test("a connection half made when another map loads is dropped", async () => {
  for (const picked of [false, true]) {
    await open(MAP);
    await inEditor(() => setMode("add-edge"));
    await node("fastqc").first().click();
    if (picked) await node("align").first().click();
    await loadOver();
    await expect(embed().locator("#line-picker")).toBeHidden();
    expect(await inEditor(() => pendingSource)).toBeNull();
    await node("align").first().click();
    await expect(embed().locator("#line-picker")).toBeHidden();
    await expectUntouched();
    await inEditor(() => setMode("select"));
  }
});

test("a text box selected when another map loads is not acted on", async () => {
  await open(noted(MAP));
  // A press on a text box alone leaves the keyboard with the page around.
  await embed()
    .locator("#preview")
    .click({ position: { x: 5, y: 5 } });
  await embed().locator('#preview [data-text-id="note"]').first().click();
  expect(await inEditor(() => [document.hasFocus(), selectedText])).toEqual([
    true,
    "note",
  ]);
  await loadOver(noted(NEXT));
  await page.keyboard.press("Delete");
  await expectUntouched(noted(NEXT));
});

test("a half-typed property when another map loads is dropped", async () => {
  await open(MAP);
  await node("align").first().click();
  const label = embed().locator("#prop-body input[type=text]").first();
  await label.focus();
  await page.keyboard.type("XYZ");
  const next = NEXT.replace("align[ALIGN]", "align[SORTED]");
  await loadOver(next);
  await page.keyboard.press("Enter");
  await expectUntouched(next);
  await expect(label).toHaveValue("SORTED");
});

test("a host's undo keeps the selection and shows the earlier values", async () => {
  const earlier = MAP.replace("align[ALIGN]", "align[EARLIER]").replace(
    "[Mapping]",
    "[Before]",
  );
  for (const [kind, id, value] of [
    ["station", "align", "EARLIER"],
    ["section", "map", "Before"],
  ]) {
    await open(MAP);
    await inEditor((target) => setSelection(target), { kind, id });
    await loadOver(earlier);
    expect(await inEditor(() => selection)).toEqual({ kind, id });
    await expect(
      embed().locator("#prop-body input[type=text]").first(),
    ).toHaveValue(value);
  }
});

test("a colour being picked when another map loads stays off it", async () => {
  // A line with no colour of its own: any write that reaches it shows.
  const plain = NEXT.replace(" | #4f7cff", "");
  for (const swatch of ["#line-colors input", "#prop-body input[type=color]"]) {
    await open(MAP);
    if (swatch.startsWith("#prop"))
      await inEditor(() => setSelection({ kind: "line", id: "main" }));
    else await embed().locator("#btn-map-settings").click();
    await clear();
    await page.evaluate(
      ([selector, source]) => {
        const frame = document.querySelector("iframe").contentWindow;
        const input = frame.document.querySelector(selector);
        input.focus();
        // The second move of the picker is written a moment after the first.
        for (const colour of ["#ff0000", "#00ff00"]) {
          input.value = colour;
          input.dispatchEvent(new frame.Event("input"));
        }
        window.say({ type: "load", source });
      },
      [swatch, plain],
    );
    await expect.poll(drawnSource).toBe(plain);
    await expectUntouched(plain);
    if (swatch.startsWith("#line"))
      await embed().locator("#btn-map-settings").click();
  }
});

test("the panel shows the next map's values before it is drawn", async () => {
  const at = (row) =>
    MAP.replace(
      "graph LR",
      `%%metro grid: prep | 0,0\n%%metro grid: map | 1,${row}\n$&`,
    );
  await open(at(0));
  await inEditor(() => setSelection({ kind: "section", id: "map" }));
  await delayRenders(1);
  await clear();
  await say(load(at(1)));
  await expect.poll(() => inEditor(() => editor.getValue())).toBe(at(1));
  expect(
    await inEditor(() =>
      [...document.querySelectorAll("#prop-body .prop-grid input")].map(
        (input) => input.value,
      ),
    ),
  ).toEqual(["1", "1"]);
  expect(await count("drawing")).toBe(0);
  await drawn();
});

test("map settings show the next map's values before it is drawn", async () => {
  const lines = (map, ids) =>
    map.replace(
      "%%metro line: main",
      `${ids.map((id) => `%%metro line: ${id} | ${id} | #222222`).join("\n")}\n$&`,
    );
  await open(lines(MAP, ["old"]));
  await embed().locator("#btn-map-settings").click();
  const next = `%%metro line_order: span\n${lines(NEXT, ["new"])}`;
  await delayRenders(1);
  await clear();
  await say(load(next));
  await expect.poll(() => inEditor(() => editor.getValue())).toBe(next);
  expect(
    await inEditor(() => [
      el("opt-line-order").value,
      ...["#line-order-list .lane-row", "#line-colors .swatch-item"].map(
        (rows) =>
          [...document.querySelectorAll(rows)].map(
            (row) => row.dataset.line ?? row.dataset.lineId,
          ),
      ),
    ]),
  ).toEqual(["span", ["new", "main"], ["new", "main"]]);
  expect(await count("drawing")).toBe(0);
  await drawn();
  await embed().locator("#btn-map-settings").click();
});

test("a hand edit's panel is gone before the next map is drawn", async () => {
  await open(MAP);
  await inEditor(() => {
    setMode("free-edit");
    setFreeSelection([{ kind: "section", id: "map" }]);
  });
  const panel = embed().locator("#prop-panel");
  await expect(panel).toBeVisible();
  await delayRenders(1);
  await clear();
  await say(load(NEXT));
  await expect.poll(() => inEditor(() => editor.getValue())).toBe(NEXT);
  expect(
    await inEditor(() => el("prop-panel").classList.contains("hidden")),
  ).toBe(true);
  expect(await count("drawing")).toBe(0);
  await drawn();
  await inEditor(() => setMode("select"));
});

test("a logo dialog open when another map loads is closed", async () => {
  await open(MAP);
  await inEditor(() => openLogo());
  await embed().locator("#logo-path").fill("logo.png");
  await loadOver();
  await expect(embed().locator("#logo-modal")).toBeHidden();
  await expectUntouched();
});

test("a line being reordered when another map loads stays put", async () => {
  const two = (map) =>
    map
      .replace("%%metro process", "%%metro line: alt | Alt | #ff7c4f\n$&")
      .replace("fastqc -->|main| trim", "fastqc -->|main,alt| trim");
  await open(two(MAP));
  await embed().locator("#btn-map-settings").click();
  const drag = (row, ...types) =>
    inEditor(
      ([index, events]) => {
        const target = document.querySelectorAll("#line-order-list .lane-row")[
          index
        ];
        for (const type of events)
          target.dispatchEvent(
            new DragEvent(type, {
              dataTransfer: new DataTransfer(),
              bubbles: true,
              cancelable: true,
            }),
          );
      },
      [row, types],
    );
  await drag(0, "dragstart");
  await loadOver(two(NEXT));
  await drag(1, "dragover", "drop");
  await expectUntouched(two(NEXT));
  await embed().locator("#btn-map-settings").click();
});

test("a file still being read when another map loads is not opened over it", async () => {
  await open(MAP);
  await delayNextWorkerCall();
  await dropFile("flowchart TD\n    A[FASTQC] --> B[TRIM]\n");
  await loadOver();
  await page.waitForTimeout(1500);
  await expectUntouched();

  // A map file goes to no renderer, so only reading it takes time.
  await open(MAP);
  await inEditor(() => {
    const read = File.prototype.text;
    File.prototype.text = async function () {
      File.prototype.text = read;
      await new Promise((done) => setTimeout(done, 1500));
      return read.call(this);
    };
  });
  await dropFile(MAP.replace("title: Small", "title: Dropped"));
  await loadOver();
  await page.waitForTimeout(1500);
  await expectUntouched();
});

test("a conversion still running when another map loads is not opened over it", async () => {
  await open(MAP);
  await delayNextWorkerCall();
  await inEditor(() => openConvert());
  await embed().locator("#convert-submit").click();
  await loadOver();
  await page.waitForTimeout(1500);
  await expect(embed().locator("#convert-modal")).toBeHidden();
  await expectUntouched();
});

test("an undo asked for on one map is not sent once another loads", async () => {
  await open(MAP);
  await clear();
  await page.evaluate((next) => {
    const frame = document.querySelector("iframe").contentWindow;
    window.nudge("align");
    frame.undoAny();
    window.say({ type: "load", source: next });
  }, NEXT);
  await expect.poll(drawnSource).toBe(NEXT);
  await page.waitForTimeout(1000);
  expect(await messages("undo")).toEqual([]);
});

test("a change that crosses a load on the way names the map it came from", async () => {
  // Typed just before leaving the frame for a control that loads another map.
  const shown = (await open(MAP)).load;
  await clear();
  await page.evaluate((next) => {
    const frame = document.querySelector("iframe").contentWindow;
    const { CodeMirror } = frame.document.querySelector(".CodeMirror");
    CodeMirror.replaceRange("%% typed\n", { line: 0, ch: 0 });
    window.say({ type: "load", source: next });
    frame.dispatchEvent(new frame.Event("blur"));
  }, NEXT);
  await expect.poll(drawnSource).toBe(NEXT);
  const [change] = await messages("change");
  expect(change.source).toContain("%% typed");
  expect(change.load).toBe(shown);
  expect((await messages("drawing")).at(-1).load).toBe(shown + 1);

  // An edit the host asks for just before loading another map.
  const again = (await open(MAP)).load;
  await clear();
  await sayAll(ignoreLate, load(NEXT));
  await expect.poll(drawnSource).toBe(NEXT);
  const sentFirst = await messages("change");
  expect(sentFirst.map((m) => m.load)).toEqual([again]);
  expect((await messages("drawing")).at(-1).load).toBe(again + 1);
});

test("hand edits that can't be read stay in the file until new ones are made", async () => {
  const editsLines = (source) => source.match(/^%%metro edits:.*$/gm);
  for (const payload of ["v2.H4sIAAAA", "v1.@@@"]) {
    const line = `%%metro edits: ${payload}`;
    await open(`${MAP}\n${line}\n`);
    const { source } = await edit({ op: "ignore", pattern: "^X$" });
    expect(editsLines(source)).toEqual([line]);
  }
  await clear();
  await moveMapSection();
  await drawn();
  const [{ source }] = await messages("change");
  expect(editsLines(source)).toEqual([expect.stringMatching(/: v1\.H4sI/)]);

  // A dropped file keeps its own, and no other map's.
  const dropped = async (text) => {
    await open(`${MAP}\n%%metro edits: v2.earlier\n`);
    await clear();
    await dropFile(text);
    await drawn();
    return editsLines((await messages("change"))[0].source);
  };
  const other = MAP.replace("title: Small", "title: Dropped");
  expect(await dropped(`${other}\n%%metro edits: v2.dropped\n`)).toEqual([
    "%%metro edits: v2.dropped",
  ]);
  expect(await dropped(other)).toBeNull();
});

test("a render the worker throws on answers with why", async () => {
  for (const fatal of [false, true]) {
    await open(MAP);
    await clear();
    await inEditor((dead) => {
      const worker = renderWorker;
      const post = worker.postMessage.bind(worker);
      worker.postMessage = (message) => {
        if (message.type !== "render") return post(message);
        worker.postMessage = post;
        setTimeout(() =>
          worker.onmessage({
            data: {
              type: "worker-error",
              id: message.id,
              operation: "render",
              error: "Error: injected",
              fatal: dead,
            },
          }),
        );
      };
    }, fatal);
    const other = MAP.replace("title: Small", "title: Other");
    await say({ type: "load", source: other });
    await drawn();
    const [drawing] = await messages("drawing");
    expect(drawing).toMatchObject({
      source: other,
      svg: null,
      error: "Error: injected",
    });
  }
});

test("an edit list is applied whole or not at all", async () => {
  await open(MAP);
  await clear();
  pageErrors.length = 0;
  const unusable = [
    null,
    { op: "constructor" },
    { op: "rename", station: "trim" },
    { op: "add-station" },
    { op: "add-station", label: "X", section: "nosuch" },
    { op: "add-station", label: "a\nb" },
    { op: "add-station", label: "X", from: "align" },
    { op: "add-station", label: "X", to: ["a\rb"] },
    { op: "delete-station", station: 5 },
    { op: "link", station: "fastqc" },
    {
      op: "link",
      station: "fastqc",
      pattern: "^F$\n%%metro style: london-tube",
    },
    { op: "unlink", station: "a\nb" },
    { op: "ignore", pattern: "  " },
  ];
  for (const op of unusable)
    await say({
      type: "edit",
      edits: [{ op: "ignore", pattern: "^HALF$" }, op],
    });
  for (const message of [
    null,
    "load",
    { type: "__proto__" },
    { type: "constructor" },
    { type: "load" },
    { type: "load", source: 42 },
    { type: "edit" },
    { type: "edit", edits: "x" },
    { type: "select", station: 5 },
  ])
    await say(message);
  await page.waitForTimeout(1500);
  // A `load` with no map still takes its number, and is answered.
  const answers = await page.evaluate(() => window.messages);
  expect(answers.map((m) => [m.type, m.busy])).toEqual([
    ["busy", false],
    ["busy", false],
  ]);
  expect(await inEditor(() => editor.getValue())).toBe(MAP);
  expect(pageErrors).toEqual([]);
});

test("a process is linked or ignored once, however it is spaced", async () => {
  await open(MAP);
  const { source } = await edit(
    { op: "ignore", pattern: "^X$" },
    { op: "ignore", pattern: " ^X$ " },
    { op: "link", station: "fastqc", pattern: "^FASTQC$ " },
    { op: "link", station: "fastqc", pattern: "^FASTQC$" },
  );
  expect(source.match(/process_ignore:.*/g)).toEqual(["process_ignore: ^X$"]);
  expect(source.match(/process: fastqc.*/g)).toEqual([
    "process: fastqc | ^FASTQC$",
  ]);
  const unlinked = await edit({
    op: "unlink",
    station: "fastqc",
    pattern: "^FASTQC$ ",
  });
  expect(unlinked.source).not.toContain("process: fastqc");
});

test("there is no help here, by button or by key", async () => {
  await open(MAP);
  await expect(embed().locator("#btn-edit-help")).toBeHidden();
  await embed().locator("#btn-map-settings").focus();
  await page.keyboard.press("?");
  await expect(embed().locator("#help-modal")).toBeHidden();
});

test("the folder is built through a symlink or an awkward path", async () => {
  const website = path.join(__dirname, "..");
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "nfm-")));
  const copy = path.join(root, "a #1 100%");
  for (const part of ["scripts", "src/lib", "src/pages/playground.astro"])
    fs.cpSync(path.join(website, part), path.join(copy, part), {
      recursive: true,
    });
  fs.cpSync(PLAYGROUND, path.join(copy, "public", "playground"), {
    recursive: true,
    filter: (source) => path.basename(source) !== "wheels",
  });
  fs.symlinkSync(path.join(website, "scripts"), path.join(root, "linked"));
  for (const [name, script] of [
    ["awkward", path.join(copy, "scripts", "build-embed.mjs")],
    ["linked", path.join(root, "linked", "build-embed.mjs")],
  ]) {
    const out = path.join(root, `${name}-out`);
    execFileSync(process.execPath, [script, out]);
    expect(fs.existsSync(path.join(out, "index.html")), name).toBe(true);
  }
  fs.rmSync(root, { recursive: true, force: true });
});

test("the runtime folder may be named without its slash", async () => {
  const runtime = path.join(folder, "embed", "runtime.json");
  const good = fs.readFileSync(runtime, "utf8");
  fs.writeFileSync(runtime, good.replace('"../pyodide/"', '"../pyodide"'));
  await page.reload();
  await sent("ready");
  await say({ type: "load", source: MAP });
  await expect
    .poll(
      async () =>
        (await messages("drawing")).length + (await messages("failed")).length,
    )
    .toBe(1);
  expect(await messages("failed")).toEqual([]);
  fs.writeFileSync(runtime, good);
});

test("a renderer that cannot start is reported", async () => {
  const runtime = path.join(folder, "embed", "runtime.json");
  const good = fs.readFileSync(runtime);
  fs.writeFileSync(runtime, JSON.stringify({ pyodide: "none/", wheels: [] }));
  await page.reload();
  await sent("failed");
  expect((await messages("failed"))[0].error).toContain("failed to start");
  fs.writeFileSync(runtime, good);
});
