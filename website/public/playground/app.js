"use strict";

const REPO = "seqeralabs/nf-metro";
// Set on <html> by the embeddable page (scripts/build-embed.mjs), where the
// page around the iframe owns the map: it loads it, saves it and keeps its
// history, over the messages embed.js handles. Nothing is stored here then.
const EMBED = document.documentElement.hasAttribute("data-nfm-embed");
// What the page around an embedded playground is told; embed.js fills it in.
const host = {
  edited() {},
  gesture() {},
  drawn() {},
  unreadableEdits() {},
  undo() {},
  redo() {},
  failed() {},
};
const storage = EMBED
  ? { getItem: () => null, setItem: () => {} }
  : {
      getItem: (key) => localStorage.getItem(key),
      setItem: (key, value) => localStorage.setItem(key, value),
    };
const DRAFT_KEY = "nf-metro-playground-draft-v2";
// Uploaded logo images (data URIs) by the repo path a %%metro logo: names,
// stored apart from the draft and sent to the worker only when they change.
const LOGO_KEY = "nf-metro-playground-logos-v1";
let logoFiles = {};
let logoFilesVersion = 0;
let logoFilesSent = -1;

// Logo paths are kept only when relative and inside the worker's sandbox
// (its map folder and the one above, where a repo's docs/ sits beside
// assets/).
function sandboxedLogoPath(path) {
  if (!path || path.startsWith("/") || path.split("/")[0].includes(":"))
    return false;
  let depth = 0;
  for (const part of path.split("/")) {
    if (part === "..") depth -= 1;
    else if (part && part !== ".") depth += 1;
    if (depth < -1) return false;
  }
  return true;
}

// An edits file's images are kept only as image data URIs at sandboxed paths.
// nf-metro reads logos with Pillow, which opens these formats but not SVG.
const LOGO_URI = /^data:image\/(png|jpeg|gif|webp);base64,/;

function acceptedLogoFiles(files) {
  if (!files || typeof files !== "object" || Array.isArray(files)) return {};
  const accepted = {};
  for (const [path, uri] of Object.entries(files)) {
    if (typeof uri !== "string" || !LOGO_URI.test(uri)) continue;
    if (sandboxedLogoPath(path)) accepted[path] = uri;
  }
  return accepted;
}

// Pixel sizes ([width, height]) of logos this browser has no file for, as a
// share link reported them. nf-metro draws a logo at a fixed height with its
// image's aspect ratio, so the placeholder standing in for one is drawn at
// this size to take the same room in the layout. A link carries only these
// sizes, never the images.
let logoSizes = {};
const MAX_LOGO_SIDE = 20000;

function acceptedLogoSizes(sizes) {
  if (!sizes || typeof sizes !== "object" || Array.isArray(sizes)) return {};
  const accepted = {};
  for (const [path, size] of Object.entries(sizes).slice(0, 16)) {
    if (!sandboxedLogoPath(path) || !Array.isArray(size)) continue;
    const [w, h] = size;
    const valid = (n) => Number.isInteger(n) && n >= 1 && n <= MAX_LOGO_SIDE;
    if (valid(w) && valid(h)) accepted[path] = [w, h];
  }
  return accepted;
}

// `path:WxH` entries, comma-separated, each path URI-encoded so commas and
// colons in it survive.
function encodeLogoSizes(sizes) {
  return Object.entries(sizes)
    .map(([path, [w, h]]) => `${encodeURIComponent(path)}:${w}x${h}`)
    .join(",");
}

function decodeLogoSizes(text) {
  const sizes = {};
  for (const entry of (text || "").split(",")) {
    const match = entry.match(/^(.+):(\d{1,5})x(\d{1,5})$/);
    if (!match) continue;
    try {
      sizes[decodeURIComponent(match[1])] = [
        Number(match[2]),
        Number(match[3]),
      ];
    } catch (_) {}
  }
  return acceptedLogoSizes(sizes);
}

const imageSizes = new Map();

function imageSize(uri) {
  const current = new Set(Object.values(logoFiles));
  for (const key of imageSizes.keys())
    if (!current.has(key)) imageSizes.delete(key);
  if (!imageSizes.has(uri)) {
    imageSizes.set(
      uri,
      new Promise((resolve) => {
        const img = new Image();
        img.onload = () =>
          resolve(
            img.naturalWidth && img.naturalHeight
              ? [img.naturalWidth, img.naturalHeight]
              : null,
          );
        img.onerror = () => resolve(null);
        img.src = uri;
      }),
    );
  }
  return imageSizes.get(uri);
}

// The size of each logo the map names by path: measured from the uploaded
// file when there is one, else as an earlier link reported it.
async function mapLogoSizes() {
  const sizes = placeholderSizes();
  for (const path of logoDirectivePaths()) {
    const size = logoFiles[path] && (await imageSize(logoFiles[path]));
    if (size) sizes[path] = size;
  }
  return acceptedLogoSizes(sizes);
}

// The placeholder sizes the worker needs: paths the map names that have no
// uploaded file but a known size.
function placeholderSizes() {
  return Object.fromEntries(
    logoDirectivePaths()
      .filter((path) => !logoFiles[path] && logoSizes[path])
      .map((path) => [path, logoSizes[path]]),
  );
}

function setLogoFiles(next) {
  logoFiles = next;
  logoFilesVersion += 1;
  try {
    storage.setItem(LOGO_KEY, JSON.stringify(logoFiles));
  } catch (_) {
    // Too large to keep locally; the logos still work for this session.
  }
}
const RECENTS_KEY = "nf-metro-playground-recents-v1";
const WELCOME_KEY = "nf-metro-playground-welcome-v1";
const MAP_HASH = /[#&](mmd|mmd-gz|edits-gz)=/;
// Read before dropMapHash clears the address bar, which can happen before the
// renderer is ready to decide on the welcome dialog.
const openedFromLink = MAP_HASH.test(location.hash);

const SEED = `%%metro title: Example Pipeline
%%metro line: qc | QC
%%metro line: main | Main

graph LR
    subgraph input [Input]
        reads[Reads]
    end
    subgraph proc [Processing]
        fastqc[FastQC]
        trim[Trim]
        align[Align]
        fastqc -->|qc,main| trim
        trim -->|main| align
    end
    subgraph results [Results]
        bam[BAM]
    end
    reads -->|qc,main| fastqc
    align -->|main| bam
`;

// Seeded into the import dialog so the expected `-with-dag` format is visible
// and Convert works out of the box; users paste over it with their own DAG.
const SAMPLE_NEXTFLOW_DAG = `flowchart TB
    subgraph " "
    v0["Channel.fromPath"]
    end
    subgraph "PIPELINE [PIPELINE]"
    v1(["FASTQC"])
    v2(["TRIM"])
    v3(["ALIGN"])
    v4(["MULTIQC"])
    end
    v0 --> v1
    v1 --> v2
    v2 --> v3
    v1 --> v4
    v3 --> v4
`;

const SOURCE_COMPLETIONS = [
  ["%%metro title: ", "Map title"],
  ["%%metro line: id | Name", "Define a route"],
  ["%%metro theme: seqera", "Map theme"],
  ["%%metro mode: light", "Light or dark output"],
  ["%%metro direction: LR", "Section direction"],
  ["%%metro grid: section | 0,0", "Place a section"],
  ["%%metro file: station | FORMAT", "File terminus"],
  ["%%metro files: station | FORMAT", "Multiple-file terminus"],
  ["%%metro dir: station | Results", "Directory terminus"],
  ["%%metro line_spread: rails", "Parallel route rails"],
  ["%%metro animate: true", "Animated route markers"],
  ["%%metro directional: true", "Direction chevrons"],
  ["subgraph section_id [Section name]", "Start a section"],
  ["station_id[Station label]", "Add a station"],
  ["source -->|line_id| target", "Connect stations"],
  ["end", "End a section"],
].map(([text, detail]) => ({ text, displayText: `${text}  -  ${detail}` }));

const el = (id) => document.getElementById(id);
// The site loads app.js with a build hash in its query string; the worker is
// requested with the same one, so both come from the same deploy.
const ASSET_QUERY = document.currentScript
  ? new URL(document.currentScript.src).search
  : "";
let editor = null;
let renderWorker = null;
let workerReady = false;
let workerRequestId = 0;
let bootTimeout = null;
// At most one render is in flight; requests made meanwhile collapse into one
// follow-up render of whatever the state is when the first one returns.
let renderInFlight = 0;
let renderQueued = false;
// An embedded playground has no map until the page around it sends one.
let hasDocument = !EMBED;
// The source the latest render request was made for, so the editor's
// debounced change render can skip a source an explicit render already sent.
let requestedSource = null;
// The source the render in flight carries.
let inFlightSource = null;
const workerRequests = new Map();
let lastSvg = "";
// The engine's own drawing, returned only while the engine view is on;
// lastSvg (what exports use) keeps the hand edits either way.
let lastEngineSvg = "";
let engineView = false;
let nfMetroVersion = "";
let buildSha = "";
let draftTimer = null;
let lastSavedSource = "";
const examples = {};

/* ------------------------------- editor -------------------------------- */

// Mirrors src/grammars/metro.tmLanguage.json (the docs' code-block grammar);
// keep the two in sync.
function defineMode() {
  const hex = { regex: /#[0-9A-Fa-f]{3,8}\b/, token: "metro-hex" };
  const number = { regex: /\b\d+(?:\.\d+)?\b/, token: "metro-number" };
  CodeMirror.defineSimpleMode("metro", {
    start: [
      {
        regex: /(%%metro)(\s+)([a-zA-Z_]+:)/,
        token: ["metro-directive", null, "metro-property"],
        next: "directive",
      },
      { regex: /%%.*/, token: "comment" },
      {
        regex: /\b(graph|flowchart)(\s+)(LR|RL|TB|TD|BT)\b/,
        token: ["metro-keyword", null, "metro-keyword"],
      },
      {
        regex:
          /\b(?:graph|flowchart|subgraph|end|direction|classDef|class|style|linkStyle)\b/,
        token: "metro-keyword",
      },
      {
        regex: /-{2,3}>|<-{2,3}|-\.->|-\.-|={2,3}>|===|~~~|--/,
        token: "metro-arrow",
      },
      { regex: /\|[^|]*\|/, token: "metro-edgelabel" },
      { regex: /[[({][^\])}]*[\])}]/, token: "metro-nodelabel" },
      hex,
      number,
      { regex: /\w+/, token: null },
    ],
    // A directive runs to the end of its line. The zero-width `sol` rule
    // drops back to `start` on the next line; CodeMirror retries the token
    // after a non-advancing state change.
    directive: [
      { regex: /(?:)/, sol: true, next: "start" },
      hex,
      {
        regex:
          /\b(?:true|false|left|right|top|bottom|bundle|centered|rails|solid|dashed|dotted|definition|span|straight|symmetric)\b/,
        token: "metro-constant",
      },
      number,
      { regex: /\w+/, token: null },
    ],
  });
}

function initEditor() {
  defineMode();
  editor = CodeMirror.fromTextArea(el("editor"), {
    mode: "metro",
    lineNumbers: true,
    lineWrapping: false,
    theme: "default",
    gutters: ["CodeMirror-linenumbers", "nfm-diagnostics"],
    extraKeys: {
      "Ctrl-Space": showSourceCompletions,
      "Cmd-Space": showSourceCompletions,
    },
  });
  editor.getInputField().setAttribute("aria-label", "Map source");
  editor.on("beforeChange", (_, change) => {
    if (change.update) takeEmbeddedEdits(change);
    noteSourceOrigin(change.origin);
  });
  editor.setValue(loadInitialSource());
  sourceBeforeTweaks = storedJson(DRAFT_KEY, null)?.sourceBeforeTweaks ?? null;
  lastSavedSource = editor.getValue();
  if (!EMBED) {
    loadHashMap();
    window.addEventListener("hashchange", loadHashMap);
  }
  const renderAfterChange = debounce(() => {
    if (editor.getValue() !== requestedSource) doRender();
  }, 300);
  editor.on("change", (_, change) => {
    // Another document: the panel shows it before it is first drawn.
    if (change.origin === "setValue") {
      refreshLineColors();
      syncDirectiveControls();
      refreshLineOrder();
      renderPropPanel();
    }
    dropMapHash();
    renderAfterChange();
    scheduleDraftSave();
    updateDocumentState();
    refreshEditsLine();
    host.edited();
  });

  // CodeMirror measures gutter and line geometry once at creation and never
  // re-measures when its container resizes; refresh() re-runs that measurement.
  if (window.ResizeObserver) {
    const refresh = debounce(() => editor.refresh(), 100);
    new ResizeObserver(refresh).observe(el("editor-pane"));
  }

  // Test hook: drive the editor and renderer from automated trials.
  window.__nfMetro = {
    getValue: () => editor.getValue(),
    setValue: (v) => editor.setValue(v),
    render: doRender,
    complete: showSourceCompletions,
    setMode,
    getMode: () => editMode,
    select: setSelection,
    getSelection: () => selection,
    addStationToSection,
    addSection,
    connect,
    renameStation,
    renameSection,
    reassignEdgeLine,
    setSectionGrid,
    deleteStation,
    deleteEdge,
    deleteSection,
    splitEdge,
    parseEdges,
    gesture: sendGesture,
    getEdits: () => freeEdits,
    getFreeSelection: () => freeSelected,
    setEdits: (edits) => setFreeEdits(edits),
    undoEdit: undoFreeEdit,
    redoEdit: redoFreeEdit,
    resetEdits: resetFreeEdits,
    getGeometry: () => lastGeometry,
    getEditReport: () => lastEditReport,
    editsDocument,
    shareUrl: () => compressedShareUrl(),
    dragSectionToCell,
    setSectionSpan,
    setLogoFile: (path, uri) => setLogoFiles({ ...logoFiles, [path]: uri }),
    previewMove: (kind, id, dx, dy) =>
      groupMove({ kind, id }, dx, dy, false).gestures,
    settle: () => renderAfterChange.flush(),
  };
}

function showSourceCompletions(instance = editor) {
  const cursor = instance.getCursor();
  const line = instance.getLine(cursor.line);
  const start = line.search(/\S|$/);
  const query = line.slice(start, cursor.ch).toLowerCase();
  const list = SOURCE_COMPLETIONS.filter((item) =>
    item.text.toLowerCase().includes(query),
  );
  CodeMirror.showHint(instance, () => ({
    from: CodeMirror.Pos(cursor.line, start),
    to: cursor,
    list: list.length ? list : SOURCE_COMPLETIONS,
  }));
}

/* -------------------------- local documents --------------------------- */

function storedJson(key, fallback) {
  try {
    return JSON.parse(storage.getItem(key)) || fallback;
  } catch (_) {
    return fallback;
  }
}

function loadInitialSource() {
  const draft = storedJson(DRAFT_KEY, null);
  if (draft && Array.isArray(draft.edits)) freeEdits = draft.edits;
  editsAnchor = freeEdits;
  logoFiles = acceptedLogoFiles(
    storedJson(LOGO_KEY, null) || draft?.logoFiles || {},
  );
  logoSizes = acceptedLogoSizes(draft?.logoSizes);
  return draft && draft.source ? draft.source : SEED;
}

function mapTitle(source = editor?.getValue() || "") {
  const match = source.match(/^\s*%%metro\s+title:\s*(.+)$/m);
  return match ? match[1].trim() : "Untitled map";
}

function updateDocumentState() {
  if (!editor) return;
  el("document-name").textContent = mapTitle();
  const changed = editor.getValue() !== lastSavedSource;
  el("draft-status").textContent = changed
    ? "Saving local draft…"
    : "Saved locally";
  el("route-source").classList.toggle("active", changed);
}

function saveDraft() {
  const source = editor.getValue();
  try {
    storage.setItem(
      DRAFT_KEY,
      JSON.stringify({
        source,
        edits: freeEdits,
        sourceBeforeTweaks,
        logoSizes: placeholderSizes(),
        title: mapTitle(source),
        updatedAt: Date.now(),
      }),
    );
    lastSavedSource = source;
    updateDocumentState();
  } catch (_) {
    el("draft-status").textContent = "Local saving unavailable";
  }
}

// A map opened from a link lives in the draft from then on, so a reload after
// editing it keeps the edits instead of reopening the link. The address bar
// only carries a map (#mmd=...) while it matches what is on screen.
function dropMapHash() {
  if (!MAP_HASH.test(location.hash)) return;
  history.replaceState(history.state, "", location.pathname + location.search);
}

// Load the map a link carries (#mmd-gz=, with #edits-gz=, or plain #mmd=),
// on page load and when a link is opened in a tab already on the playground.
// The draft it replaces is kept in Recent maps.
async function loadHashMap() {
  let map;
  try {
    map = await readHashMap();
  } catch (err) {
    dropMapHash();
    toast(
      err instanceof LinkTooLarge
        ? "This link's map is too large to open"
        : "This link couldn't be read",
    );
    return;
  }
  if (!map) return;
  const current = editor.getValue();
  if (current !== map.source) archiveSource();
  adoptFreeEdits(map.edits);
  logoSizes = map.logoSizes;
  if (map.editsUnreadable) toast("This link's hand edits couldn't be read");
  if (current === map.source) {
    saveDraft();
    dropMapHash();
    doRender();
  } else {
    editor.setValue(map.source);
    editor.clearHistory();
  }
}

function scheduleDraftSave() {
  clearTimeout(draftTimer);
  draftTimer = setTimeout(saveDraft, 450);
}

function recentDocuments() {
  return storedJson(RECENTS_KEY, []);
}

// Keeps the open map in Recent maps with its hand edits and the logo sizes
// its placeholders use, so reopening it restores both.
function archiveSource() {
  const source = editor.getValue();
  if (!source.trim() || source === SEED) return;
  const recents = recentDocuments().filter((entry) => entry.source !== source);
  recents.unshift({
    id: String(Date.now()),
    title: mapTitle(source),
    source,
    edits: freeEdits,
    logoSizes: placeholderSizes(),
    updatedAt: Date.now(),
  });
  try {
    storage.setItem(RECENTS_KEY, JSON.stringify(recents.slice(0, 8)));
  } catch (_) {}
  refreshRecents();
}

function refreshRecents() {
  const select = el("recent-select");
  if (!select) return;
  select.replaceChildren(new Option("Choose…", ""));
  recentDocuments().forEach((entry) => {
    const option = new Option(entry.title, entry.id);
    option.title = new Date(entry.updatedAt).toLocaleString();
    select.append(option);
  });
}

function loadRecent(id) {
  const entry = recentDocuments().find((item) => item.id === id);
  if (!entry) return;
  archiveSource();
  adoptFreeEdits(Array.isArray(entry.edits) ? entry.edits : []);
  logoSizes = { ...logoSizes, ...acceptedLogoSizes(entry.logoSizes) };
  editor.setValue(entry.source);
  el("recent-select").value = "";
  toast(`Opened ${entry.title}`);
}

function replaceDocument(source, message) {
  archiveSource();
  discardFreeEdits();
  editor.setValue(source);
  editor.clearHistory();
  saveDraft();
  showMobileView("source");
  if (message) toast(message);
}

function newDocument() {
  if (
    editor.getValue() !== lastSavedSource &&
    !confirm("Start a new map? Your current work is saved in Recent maps.")
  )
    return;
  replaceDocument(SEED, "Started a new map");
}

async function openSourceFile(file) {
  if (!file) return;
  // A document opened while this one is being read takes its place.
  const asked = documentGeneration;
  const source = await file.text();
  if (asked !== documentGeneration) return;
  const edits = parseEditsFile(source);
  if (edits) {
    openEditsDocument(edits, file.name);
    return;
  }
  if (
    /^\s*(?:flowchart|graph)\s+(?:TB|TD)\b/m.test(source) &&
    !source.includes("%%metro")
  ) {
    if (!workerReady) {
      toast("The DAG importer is still loading");
      return;
    }
    setRenderStatus("Converting Nextflow DAG", "loading");
    let result;
    try {
      result = await workerCall("convert", { source });
    } catch (err) {
      result = { ok: false, error: err.message };
    }
    if (asked !== documentGeneration) return;
    if (!result.ok) {
      setRenderStatus("Conversion failed", "error");
      showError(`Conversion failed: ${result.error}`);
      return;
    }
    replaceDocument(result.mmd, `Imported ${file.name}`);
    return;
  }
  replaceDocument(source, `Opened ${file.name}`);
}

// An edits file carries its whole map, so opening one opens that map with
// its hand edits in place.
function parseEditsFile(text) {
  let doc;
  try {
    doc = JSON.parse(text);
  } catch (_) {
    return null;
  }
  return doc && doc.format === EDITS_FORMAT ? doc : null;
}

function openEditsDocument(doc, name) {
  if (doc.version !== EDITS_VERSION || typeof doc.source !== "string") {
    showError(
      `${name} is an nf-metro edits file this playground cannot read ` +
        `(version ${doc.version}).`,
    );
    return;
  }
  // The file's own edits win over any edits line in its source.
  replaceDocument(
    splitEmbeddedEdits(doc.source).source,
    `Opened ${name} with its hand edits`,
  );
  freeEdits = Array.isArray(doc.edits) ? doc.edits : [];
  editsAnchor = freeEdits;
  lastPlanKey = null;
  const images = acceptedLogoFiles(doc.files);
  if (Object.keys(images).length) setLogoFiles({ ...logoFiles, ...images });
  el("free-edit-comment").value = doc.comment || "";
  saveDraft();
  setMode("free-edit");
  doRender();
}

function setRenderStatus(message, state) {
  const status = el("render-status");
  if (!status) return;
  status.dataset.state = state;
  const text = status.querySelector(".status-text");
  if (text) text.textContent = message;
  else
    status.replaceChildren(
      Object.assign(document.createElement("span"), {
        className: "status-dot",
      }),
      document.createTextNode(message),
    );
}

/* --------------------------------- boot -------------------------------- */

function setBootMsg(msg) {
  el("boot-msg").textContent = msg;
  setRenderStatus(msg, "loading");
}

function showBootFailure(message) {
  host.failed(message);
  clearTimeout(bootTimeout);
  setBootMsg(message);
  setRenderStatus("Renderer unavailable", "error");
  el("boot").querySelector(".spinner").classList.add("hidden");
  el("boot-retry").classList.remove("hidden");
}

function workerCall(type, payload = {}) {
  return new Promise((resolve, reject) => {
    const id = ++workerRequestId;
    workerRequests.set(id, { resolve, reject });
    renderWorker.postMessage({ type, id, ...payload });
  });
}

function rejectWorkerRequests(reason) {
  workerRequests.forEach(({ reject }) => reject(new Error(reason)));
  workerRequests.clear();
}

// Where an embedding site serves the runtime, or undefined for the CDN's.
async function hostedRuntime() {
  if (!EMBED) return undefined;
  const response = await fetch("runtime.json");
  if (!response.ok) throw new Error(`runtime.json: ${response.status}`);
  return response.json();
}

function boot() {
  clearTimeout(bootTimeout);
  if (renderWorker) {
    renderWorker.terminate();
    rejectWorkerRequests("The renderer restarted");
  }
  workerReady = false;
  renderInFlight = 0;
  el("boot").classList.remove("hidden");
  el("boot").querySelector(".spinner").classList.remove("hidden");
  el("boot-retry").classList.add("hidden");
  setBootMsg("Loading the browser runtime");
  // A hosted runtime is Pyodide's module build, which needs a module worker.
  renderWorker = new Worker(`worker.js${ASSET_QUERY}`, {
    type: EMBED ? "module" : "classic",
  });
  logoFilesSent = -1;
  renderWorker.onmessage = ({ data }) => {
    if (data.type === "progress") {
      setBootMsg(data.message);
      return;
    }
    if (data.type === "ready") {
      clearTimeout(bootTimeout);
      workerReady = true;
      nfMetroVersion = data.version;
      el("runtime-version").textContent = `nf-metro ${nfMetroVersion}`;
      setThemeOptions(data.themes);
      setRenderStatus("Renderer ready", "ready");
      el("route-layout").classList.add("complete");
      if (!openedFromLink) showWelcomeIfNeeded();
      el("boot").classList.add("hidden");
      if (crashedSource === null || editor.getValue() !== crashedSource) {
        crashedSource = null;
        doRender();
      } else {
        renderQueued = false;
        settleRenderQueue();
        setRenderStatus("Renderer restarted; Retry renders the map", "error");
      }
      window.__nfMetroReady = true;
      return;
    }
    if (data.type === "boot-error") {
      showBootFailure(`Renderer failed to start: ${data.error}`);
      return;
    }
    if (data.type === "render-result") {
      handleRenderResult(data);
      return;
    }
    if (data.type === "worker-error" && data.operation === "render") {
      handleRenderFailure(data);
      return;
    }
    const pending = workerRequests.get(data.id);
    if (!pending) return;
    workerRequests.delete(data.id);
    if (data.type === "worker-error") pending.reject(new Error(data.error));
    else pending.resolve(data.result);
  };
  renderWorker.onerror = (event) => {
    showBootFailure(`Renderer failed to start: ${event.message}`);
  };
  bootTimeout = setTimeout(
    () =>
      showBootFailure(
        "Renderer startup timed out. Check your connection and retry.",
      ),
    90000,
  );
  const worker = renderWorker;
  hostedRuntime().then(
    (runtime) => worker.postMessage({ type: "boot", runtime }),
    (error) => showBootFailure(`Renderer failed to start: ${error.message}`),
  );
}

/* -------------------------------- render ------------------------------- */

function currentOptions() {
  // Layout/style directives live in the source (parsed on render); only the
  // preview-overlay toggles are passed as render overrides here.
  return {
    mode: modeFromSource(),
    debug: el("opt-debug").checked,
    layout_options: {
      // Always on: a guard failure on a novel/edge-case topology should
      // still produce a render (with a visible warning) instead of leaving
      // the preview blank.
      permissive: true,
    },
    edits: freeEdits,
    anchor: pendingGestures.length ? null : editsAnchor,
    gestures: pendingGestures.slice(),
    have_plan: lastPlanKey,
    files: logoFilesSent === logoFilesVersion ? undefined : logoFiles,
    logo_sizes: placeholderSizes(),
    engine_svg: engineView,
  };
}

function diagnosticPosition(message) {
  const match = String(message || "").match(
    /line\s+(\d+)(?:[, :] +column\s+(\d+))?/i,
  );
  if (!match) return null;
  return {
    line: Math.max(0, Number(match[1]) - 1),
    ch: Math.max(0, Number(match[2] || 1) - 1),
  };
}

function setDiagnosticMarker(position, severity) {
  const marker = document.createElement("span");
  marker.className = `diagnostic-marker ${severity}`;
  marker.textContent = severity === "warning" ? "!" : "×";
  marker.title = severity === "warning" ? "Layout warning" : "Source error";
  editor.setGutterMarker(position.line, "nfm-diagnostics", marker);
}

function clearDiagnosticMarker() {
  editor.clearGutter("nfm-diagnostics");
}

let errorText = "";

// `action` ({ label, run }) adds a button after the message; `title` replaces
// the default heading. The box is a polite live region, so it is rebuilt (and
// announced) only when its content changes.
function showError(msg, severity = "error", { action = null, title } = {}) {
  const box = el("error");
  const heading =
    title || (severity === "warning" ? "Layout warning" : "Source error");
  const text = msg ? [severity, heading, msg, action?.label].join("\n") : "";
  // The gutter marker goes whenever the editor rewrites that line, so it is
  // put back even when the message itself is unchanged.
  const position = msg ? diagnosticPosition(msg) : null;
  clearDiagnosticMarker();
  if (position) setDiagnosticMarker(position, severity);
  if (text === errorText) return;
  errorText = text;
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
    box.dataset.severity = "";
  } else {
    box.replaceChildren();
    box.dataset.severity = severity;
    const label = document.createElement("strong");
    label.textContent = heading;
    const text = document.createElement("span");
    text.textContent = msg;
    const buttons = document.createElement("div");
    buttons.className = "diagnostic-actions";
    box.append(label, text, buttons);
    if (position) {
      const jump = document.createElement("button");
      jump.className = "diagnostic-jump";
      jump.textContent = `Go to line ${position.line + 1}`;
      jump.addEventListener("click", () => {
        editor.setCursor(position);
        editor.focus();
      });
      buttons.append(jump);
    }
    if (action) {
      const button = document.createElement("button");
      button.className = "diagnostic-jump";
      button.textContent = action.label;
      button.addEventListener("click", () => {
        showError(null);
        action.run();
      });
      buttons.append(button);
    }
    // A dismissed warning keeps its errorText, so the identical warning from
    // the next render stays hidden; an error shows again on its next render.
    const dismiss = document.createElement("button");
    dismiss.className = "diagnostic-dismiss";
    dismiss.textContent = "\u00d7";
    dismiss.title = "Dismiss";
    dismiss.setAttribute("aria-label", "Dismiss");
    dismiss.addEventListener("click", () => {
      box.classList.add("hidden");
      if (severity !== "warning") errorText = null;
    });
    buttons.append(dismiss);
    box.classList.remove("hidden");
  }
}

function doRender() {
  if (!hasDocument) return;
  requestedSource = editor.getValue();
  if (!workerReady || renderInFlight) {
    renderQueued = true;
    return;
  }
  renderQueued = false;
  const id = ++workerRequestId;
  renderInFlight = id;
  inFlightSource = requestedSource;
  noteRenderGestures(id);
  el("preview").classList.add("rendering");
  showStalePreview(Boolean(lastSvg));
  setRenderStatus("Rendering map", "loading");
  el("route-layout").classList.add("active");
  renderWorker.postMessage({
    type: "render",
    id,
    mmd: requestedSource,
    options: JSON.stringify(currentOptions()),
  });
  logoFilesSent = logoFilesVersion;
}

// Sends the render requested while the last one was in flight, if any. Runs
// only once a result has been applied, so the follow-up carries its state.
function settleRenderQueue() {
  if (renderQueued) {
    doRender();
    return;
  }
  el("preview").classList.remove("rendering");
  el("route-layout").classList.remove("active");
}

// The worker threw instead of returning a result: the gestures that render
// carried are dropped. A newer queued render is still sent, and reports for
// itself. A runtime that cannot recover is restarted, but the source that
// crashed it is not re-rendered on its own (it would crash it again).
function handleRenderFailure({ id, error, fatal }) {
  if (id !== renderInFlight) return;
  renderInFlight = 0;
  const sent =
    id === gestureRenderId && !renderReplaced() ? gesturesInFlight : 0;
  if (sent) {
    pendingGestures.splice(0, sent);
    if (!pendingGestures.length) releaseGestureWaiters();
    updateFreeEditStatus();
  }
  const retry = { label: "Retry", run: retryRender };
  if (fatal) {
    crashedSource = inFlightSource;
    renderQueued = false;
    showError(`It crashed and was restarted: ${error}`, "error", {
      title: "Renderer error",
      action: retry,
    });
    host.drawn({ ok: false, error });
    boot();
    return;
  }
  settleRenderQueue();
  if (renderQueued || renderInFlight) return;
  el("route-layout").classList.add("error");
  showStalePreview(true, error);
  setRenderStatus("Render failed", "error");
  showError(error, "error", { title: "Renderer error", action: retry });
  host.drawn({ ok: false, error });
}

// The source whose render crashed the runtime, held back from the automatic
// render a restarted worker would otherwise send.
let crashedSource = null;

function retryRender() {
  crashedSource = null;
  doRender();
}

// The error box sits in the source pane, which free edit and Hide collapse,
// so a failed render also names its cause over the canvas.
function showStalePreview(show, reason = "") {
  const banner = el("stale-preview");
  const cause =
    String(reason)
      .split("\n")
      .find((line) => line.trim()) || "";
  const parts = [];
  if (lastSvg) parts.push("Showing the previous render");
  if (cause) parts.push(`Render failed: ${cause}`);
  banner.textContent = parts.join(". ");
  banner.classList.toggle("hidden", !show || !parts.length);
}

function reportRender(res, duration) {
  settleGridDrop(res);
  const warnings =
    res.warnings && res.warnings.length ? res.warnings.join("\n\n") : "";
  if (!res.ok) {
    const parts = warnings ? [warnings, res.error] : [res.error];
    showError(friendlyRenderError(parts.join("\n\n")), "error");
    setRenderStatus(`Render failed after ${duration} ms`, "error");
    el("route-layout").classList.add("error");
  } else if (warnings) {
    showError(friendlyRenderError(warnings), "warning");
    setRenderStatus(`Rendered with warnings in ${duration} ms`, "warning");
    el("route-layout").classList.add("warning");
  } else {
    showError(null);
    const stand = res.logo_placeholders || [];
    setRenderStatus(
      stand.length
        ? `Rendered in ${duration} ms, with a placeholder for ${stand.join(", ")} (upload it with Logo)`
        : `Rendered in ${duration} ms`,
      "ready",
    );
    el("route-layout").classList.remove("error", "warning");
    el("route-layout").classList.add("complete");
  }
}

function handleRenderResult({ id, result: res, duration }) {
  if (id !== renderInFlight) return;
  renderInFlight = 0;
  showStalePreview(
    !renderQueued && !res.ok,
    renderQueued ? "" : res.error || "",
  );
  if (res.svg) {
    lastSvg = res.svg;
    lastEngineSvg = res.engine_svg || "";
    el("preview").innerHTML = shownSvg();
    applyZoom();
  }
  // With a newer render queued, this one is drawn but only that one reports.
  if (!renderQueued) reportRender(res, duration);
  refreshLineColors();
  syncDirectiveControls();
  refreshLineOrder();
  // A replaced document's drawing says nothing of what this one holds.
  if (!renderReplaced()) {
    reapplySelection();
    onFreeEditRender(id, res);
  }
  refreshEditsLine();
  settleRenderQueue();
  host.drawn(res);
}

/* ------------------------- keyboard selection ------------------------- */

// The canvas is pointer-driven, so the command palette is the keyboard route
// to the selection: it lists every drawn section and station by name, and
// choosing one selects it as a click would and moves focus into its panel.
function selectionCommands() {
  const geo = lastGeometry;
  if (!geo) return [];
  const named = (kind, id, name) => ({
    label: name && name !== id ? `${name} (${id})` : id,
    group: `Select ${kind}`,
    run: () => selectFromKeyboard(kind, id),
  });
  const sectionNames = new Map(sectionBlocks().map((b) => [b.id, b.name]));
  return [
    ...Object.keys(geo.sections).map((id) =>
      named("section", id, (sectionNames.get(id) || "").trim()),
    ),
    ...Object.keys(geo.stations).map((id) =>
      named("station", id, stationLabel(id)),
    ),
  ];
}

function selectFromKeyboard(kind, id) {
  if (editMode === "free-edit") setFreeSelection([{ kind, id }]);
  else {
    if (editMode !== "select") setMode("select");
    setSelection({ kind, id });
  }
  const target = el("prop-body").querySelector("input, select, button");
  (target || el("prop-close")).focus();
}

/* --------------------------------- zoom -------------------------------- */

// null = fit-to-view (responsive); a number is a scale factor on the SVG's
// intrinsic (viewBox) size. Re-applied after every render since the <svg> is
// replaced.
let zoomFactor = null;
const ZOOM_STEP = 1.25;
const ZOOM_MIN = 0.1;
const ZOOM_MAX = 8;

function viewBoxWidth(svg) {
  const m = (svg.getAttribute("viewBox") || "").match(
    /[-\d.]+ [-\d.]+ ([-\d.]+) [-\d.]+/,
  );
  return m ? parseFloat(m[1]) : svg.getBoundingClientRect().width;
}

function applyZoom() {
  const svg = el("preview").querySelector("svg");
  if (!svg) return;
  el("preview").classList.toggle("zoomed", zoomFactor !== null);
  if (zoomFactor === null) {
    svg.style.maxWidth = "100%";
    svg.style.width = "";
    svg.style.height = "";
  } else {
    svg.style.maxWidth = "none";
    svg.style.width = viewBoxWidth(svg) * zoomFactor + "px";
    svg.style.height = "auto";
  }
}

function currentScale() {
  const svg = el("preview").querySelector("svg");
  if (!svg) return 1;
  return svg.getBoundingClientRect().width / viewBoxWidth(svg);
}

function zoomBy(step) {
  // Starting from fit, continue smoothly from the currently displayed scale.
  const base = zoomFactor === null ? currentScale() : zoomFactor;
  zoomFactor = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, base * step));
  applyZoom();
}

function zoomFit() {
  zoomFactor = null;
  applyZoom();
}

/* ------------------------- directive controls ------------------------- */

// Controls that change the map's layout or styling are source-of-truth: each
// writes a `%%metro <key>:` directive into the editor and is synced back from
// it, so the change is saved with the map and travels with export/share. (The
// animate/chevrons/debug toggles are preview overlays handled separately.)

// The selector picks the theme; light/dark is the separate Mode control, so
// theme and mode stay independent. Its options are the built-in themes the
// loaded nf-metro reports (see setThemeOptions); the markup lists the common
// ones so the selector is usable before the renderer starts.
function themeKeys() {
  return [...el("opt-theme").options].map((option) => option.value);
}

function setThemeOptions(names) {
  const select = el("opt-theme");
  const known = new Set(themeKeys());
  for (const name of names || []) {
    if (known.has(name)) continue;
    const label = name.replace(/-/g, " ");
    select.append(new Option(label[0].toUpperCase() + label.slice(1), name));
  }
  select.value = themeKeyFromSource();
}

// [control id, directive key, kind]
const DIRECTIVE_CONTROLS = [
  ["opt-line-spread", "line_spread", "choice"],
  ["opt-diamond-style", "diamond_style", "choice"],
  ["opt-line-order", "line_order", "choice"],
  ["opt-center-ports", "center_ports", "bool"],
  ["opt-animate", "animate", "bool"],
  ["opt-directional", "directional", "bool"],
  ["opt-compact-offsets", "compact_offsets", "bool"],
  ["opt-track-gap", "track_gap", "number"],
  ["opt-font-scale", "font_scale", "number"],
  ["opt-stroke-scale", "stroke_scale", "number"],
  ["opt-fold-threshold", "fold_threshold", "number"],
  ["opt-x-spacing", "x_spacing", "number"],
  ["opt-y-spacing", "y_spacing", "number"],
];

function readDirective(key) {
  const m = editor
    .getValue()
    .match(new RegExp(`^\\s*%%metro\\s+${key}:\\s*(.+?)\\s*$`, "m"));
  return m ? m[1] : null;
}

// value === null removes the directive line; otherwise it is set (inserted
// after a %%metro title: line if present, else at the top - directives must
// precede the graph block).
const setDirective = asOneEdit(function setDirective(key, value) {
  const lines = editor.getValue().split("\n");
  const idx = lines.findIndex((l) =>
    new RegExp(`^\\s*%%metro\\s+${key}:`).test(l),
  );
  if (value === null) {
    if (idx >= 0)
      editor.replaceRange("", { line: idx, ch: 0 }, { line: idx + 1, ch: 0 });
  } else if (idx >= 0) {
    const updated = lines[idx].replace(
      new RegExp(`(%%metro\\s+${key}:\\s*).*`),
      (_, head) => head + value,
    );
    editor.replaceRange(
      updated,
      { line: idx, ch: 0 },
      { line: idx, ch: lines[idx].length },
    );
  } else {
    const titleIdx = lines.findIndex((l) => /^\s*%%metro\s+title:/.test(l));
    const at = titleIdx >= 0 ? titleIdx + 1 : 0;
    editor.replaceRange(`%%metro ${key}: ${value}\n`, { line: at, ch: 0 });
  }
});

function applyDirectiveControl(id, key, kind) {
  const control = el(id);
  let value;
  if (kind === "bool") {
    value = control.checked ? "true" : null;
  } else {
    const raw = control.value.trim();
    value = raw === "" ? null : raw;
  }
  setDirective(key, value);
  doRender();
}

// The map's theme value: the last `%%metro theme:` or `%%metro style:` line
// wins, as in the parser. Empty with none.
function themeDirectiveValue() {
  let value = "";
  for (const line of editor.getValue().split("\n")) {
    const m = line.match(/^\s*%%metro\s+(?:theme|style):\s*(.+?)\s*$/);
    if (m) value = m[1];
  }
  return value;
}

// The selector's value for the map's `%%metro theme:` (or `style:`): "default" with none,
// else the style itself, which matches no option (so the selector shows
// none) for a stack, a theme file, or a name this nf-metro does not know.
// The renderer always reads the style from the source itself.
function themeKeyFromSource() {
  return themeDirectiveValue().trim().toLowerCase() || "default";
}

// Every stack starts from `default`, so picking it drops the directive.
function setThemeDirective(themeKey) {
  editor.operation(() => {
    setDirective("style", null);
    setDirective("theme", themeKey === "default" ? null : themeKey);
  });
  doRender();
}

// Render mode (light/dark) is a property of the produced map, distinct from the
// playground UI theme. It defaults to the UI theme but is set independently via
// the Mode control, persisted as %%metro mode: so it travels with the map.
// The map's own `%%metro mode:`, or "" when it sets none and follows the site.
function declaredMode() {
  const value = (readDirective("mode") || "").toLowerCase();
  return value === "light" || value === "dark" ? value : "";
}

function modeFromSource() {
  // The host saves the drawing, which must not depend on its theme.
  if (EMBED) return declaredMode() || null;
  return (
    declaredMode() ||
    (document.documentElement.dataset.theme === "light" ? "light" : "dark")
  );
}

// The preview SVG inherits the preview container's color-scheme (it carries no
// scheme of its own). A declared mode pins it; with none the container
// inherits the playground's scheme, which tracks the site theme, so the map
// follows a theme switch with no re-render.
function applyPreviewMode(mode) {
  el("preview").style.colorScheme = mode;
}

function setModeDirective(mode) {
  setDirective("mode", mode || null);
  applyPreviewMode(mode);
  doRender();
}

const _TRUE = new Set(["true", "yes", "1"]);

function syncDirectiveControls() {
  const focused = document.activeElement;
  const themeControl = el("opt-theme");
  if (themeControl !== focused) themeControl.value = themeKeyFromSource();
  const mode = declaredMode();
  const modeControl = el("opt-mode");
  if (modeControl !== focused) modeControl.value = mode;
  applyPreviewMode(mode);
  for (const [id, key, kind] of DIRECTIVE_CONTROLS) {
    const control = el(id);
    if (control === focused && kind !== "bool") continue;
    const value = readDirective(key);
    if (kind === "bool")
      control.checked = _TRUE.has((value || "").toLowerCase());
    else control.value = value ?? "";
  }
}

/* ----------------------------- line colors ---------------------------- */

function expandHex(hex) {
  if (/^#[0-9a-fA-F]{3}$/.test(hex)) {
    return "#" + hex.slice(1).replace(/./g, (c) => c + c);
  }
  return /^#[0-9a-fA-F]{6}$/.test(hex) ? hex : null;
}

// The comma-separated colours of a `%%metro line:` colour field, a
// `light-dark(...)` wrapper unwrapped; commas inside parentheses stay put.
function splitColorField(text) {
  const inner = text.match(/^light-dark\((.*)\)$/i);
  const parts = [];
  let depth = 0;
  let start = 0;
  const body = inner ? inner[1] : text;
  for (let i = 0; i < body.length; i++) {
    if (body[i] === "(") depth++;
    else if (body[i] === ")") depth--;
    else if (body[i] === "," && depth === 0) {
      parts.push(body.slice(start, i).trim());
      start = i + 1;
    }
  }
  parts.push(body.slice(start).trim());
  return parts.filter(Boolean);
}

const LINE_STYLE_WORDS = new Set(["solid", "dashed", "dotted"]);

// The index, among a declaration's `|` fields, of its colour: the first field
// after the name that is not empty, a style word or `inactive`; -1 for none.
function colorFieldIndex(fields) {
  for (let i = 2; i < fields.length; i++) {
    const word = fields[i].toLowerCase();
    if (word && !LINE_STYLE_WORDS.has(word) && word !== "inactive") return i;
  }
  return -1;
}

// Whether *field*, a `%%metro line:` colour field, holds only colours the
// browser can read, as the parser does; an empty field holds none.
function isReadableColorField(field) {
  const parts = splitColorField(field);
  return (
    parts.length > 0 &&
    parts.every((c) => typeof CSS === "undefined" || CSS.supports("color", c))
  );
}

// Every `%%metro line:` declaration. `color` is the colour as written, empty
// for a line that takes its theme's colour; `pinned` says it names one.
function parseLineDefs() {
  const defs = [];
  const doc = editor.getValue().split("\n");
  doc.forEach((line, n) => {
    const m = line.match(/^\s*%%metro\s+line:\s*(.*)$/);
    if (!m) return;
    const fields = m[1].split("|").map((f) => f.trim());
    if (fields.length < 2 || !fields[0] || !fields[1]) return;
    const at = colorFieldIndex(fields);
    const color = at < 0 ? "" : fields[at];
    defs.push({
      line: n,
      id: fields[0],
      name: fields[1],
      color,
      pinned: isReadableColorField(color),
      light: splitColorField(color)[0] || "",
    });
  });
  return defs;
}

// A computed `rgb(r, g, b)` colour as `#rrggbb`, for an <input type="color">.
function rgbToHex(rgb) {
  const m = (rgb || "").match(/rgba?\(\s*(\d+)[,\s]+(\d+)[,\s]+(\d+)/);
  if (!m) return expandHex(rgb);
  return (
    "#" +
    [m[1], m[2], m[3]]
      .map((n) => Number(n).toString(16).padStart(2, "0"))
      .join("")
  );
}

// The hex a line's swatch shows: its pinned light colour, else what the
// preview draws for it under the current theme and mode.
function swatchColor(def) {
  return expandHex(def.light) || rgbToHex(lineColor(def.id)) || "#888888";
}

// Rebuild the swatch row only when the set of lines changes, not when a colour
// changes: tearing down a live <input type="color"> would freeze the picker
// the user is dragging in. Colours are refreshed in place instead.
let lineColorSignature = "";

function refreshLineColors() {
  const defs = parseLineDefs();
  const signature = defs.map((d) => `${d.line}:${d.id}`).join("|");
  const box = el("line-colors");
  if (signature !== lineColorSignature) {
    lineColorSignature = signature;
    box.textContent = "";
    defs.forEach((def) => {
      const item = document.createElement("span");
      item.className = "swatch-item";
      item.dataset.lineId = def.id;
      const label = document.createElement("label");
      label.className = "swatch";
      const input = document.createElement("input");
      input.type = "color";
      wireLineColorInput(input, def.id);
      const span = document.createElement("span");
      span.textContent = def.id;
      label.append(input, span);
      const reset = document.createElement("button");
      reset.type = "button";
      reset.className = "swatch-reset ghost";
      reset.textContent = "\u21ba";
      reset.title = `Use the theme colour for ${def.id}`;
      reset.setAttribute("aria-label", reset.title);
      reset.addEventListener("click", () => setLineColor(def.id, null));
      item.append(label, reset);
      box.append(item);
    });
  }
  refreshPinnedColorsHint(defs.filter((d) => d.pinned).length);
  defs.forEach((def, i) => {
    const item = box.children[i];
    const label = item.firstChild;
    const input = label.firstChild;
    label.title = `${def.name} (${def.pinned ? def.color : "theme colour"})`;
    item.lastChild.hidden = !def.pinned;
    if (input !== document.activeElement) input.value = swatchColor(def);
  });
}

// Shows how many lines keep their own colour, with a button that hands every
// one of them back to the theme as a single undoable edit.
function refreshPinnedColorsHint(pinned) {
  el("pinned-colors-hint").classList.toggle("hidden", pinned === 0);
  el("btn-reset-line-colors").hidden = pinned === 0;
  el("pinned-colors-text").textContent =
    pinned === 1
      ? "1 line has its own color, so the theme's color does not apply to it."
      : `${pinned} lines have their own colors, so the theme's colors do not apply to them.`;
}

const useThemeColorsForAll = asOneEdit(function useThemeColorsForAll() {
  const lines = editor.getValue().split("\n");
  stripLineColors(lines.join("\n"))
    .split("\n")
    .forEach((text, n) => {
      if (text !== lines[n]) replaceLine(n, text);
    });
  doRender();
});

// Rewrite the `%%metro line:` declarations in `order`, each keeping the slot
// one of them held, as one undo step. With `line_order: definition` (the
// default) this order is the order lines take across every bundle.
function reorderLineDefs(order) {
  const defs = parseLineDefs();
  const text = new Map(defs.map((d) => [d.id, editor.getLine(d.line)]));
  if (order.length !== defs.length || order.some((id) => !text.has(id))) return;
  editor.operation(() =>
    defs.forEach((d, i) => replaceLine(d.line, text.get(order[i]))),
  );
  doRender();
}

function lineOrderControl(current) {
  const wrap = document.createElement("div");
  const ids = parseLineDefs().map((d) => d.id);
  if (ids.length < 2) return wrap;
  wrap.append(
    orderList(ids, reorderLineDefs, {
      before: "earlier",
      after: "later",
      current,
    }),
  );
  if (el("opt-line-order").value === "span") {
    const note = document.createElement("div");
    note.className = "prop-empty";
    note.textContent =
      "Line order is span, so the map orders lines by their span instead.";
    wrap.append(note);
  }
  return wrap;
}

function refreshLineOrder() {
  const box = el("line-order-list");
  const fresh = document.createElement("div");
  fresh.append(lineOrderControl());
  patchChildren(box, fresh);
  restoreLaneFocus(box);
}

// *doc* with the colour removed from every `%%metro line:` declaration that
// has one, so each line follows the theme. Other fields stay where they are.
function stripLineColors(doc) {
  return doc
    .split("\n")
    .map((line) =>
      /^\s*%%metro\s+line:/.test(line) ? rewriteColorField(line, null) : line,
    )
    .join("\n");
}

// *text*, a `%%metro line:` declaration, with its colour set to *hex*, or
// removed when *hex* is null; every other field stays. A `light, dark` pair
// keeps its dark half when the light one changes.
function rewriteColorField(text, hex) {
  const head = text.match(/^(\s*%%metro\s+line:)(.*)$/);
  const parts = head[2].split("|");
  const at = colorFieldIndex(parts.map((f) => f.trim()));
  const dark = at < 0 ? undefined : splitColorField(parts[at].trim())[1];
  const value = hex === null ? "" : dark ? `${hex}, ${dark}` : hex;
  if (at >= 0 && value) {
    const [, lead = "", trail = ""] = parts[at].match(/^(\s*).*?(\s*)$/) || [];
    parts[at] = (lead || " ") + value + trail;
  } else if (at >= 0) {
    parts.splice(at, 1);
  } else if (value) {
    parts[1] = parts[1].trimEnd() + " ";
    parts.splice(2, 0, " " + value + (parts.length > 2 ? " " : ""));
  }
  return head[1] + parts.join("|").replace(/\s+$/, "");
}

// Sets the colour field of line *lineId*, inserting it when the line takes its
// theme's colour. A null *hex* empties the field, returning the line to the
// theme. A `light, dark` pair keeps its dark half when the light one changes.
function setLineColor(lineId, hex, origin) {
  const def = lineDef(lineId);
  if (!def) return;
  const text = editor.getLine(def.line);
  editor.replaceRange(
    rewriteColorField(text, hex),
    { line: def.line, ch: 0 },
    { line: def.line, ch: text.length },
    origin,
  );
  doRender();
}

let originSeq = 0;

// CodeMirror folds consecutive changes whose shared origin starts with "*"
// into one undo step.
function foldingOrigin(tag) {
  return `*${tag}-${++originSeq}`;
}

// A colour picker fires `input` continuously while dragged, so the source is
// rewritten at most every 100 ms: `write(value, origin)` is called as the
// picker moves, every call of one drag sharing an origin (one undo step), and
// `done` fires when the drag ends.
function wireColorInput(input, write, done = () => {}) {
  let origin = foldingOrigin("colour");
  const apply = throttle(() => write(input.value, origin), 100);
  input.addEventListener("input", apply);
  input.addEventListener("change", () => {
    apply.flush();
    done();
    origin = foldingOrigin("colour");
  });
}

function wireLineColorInput(input, lineId) {
  wireColorInput(input, (value, origin) => setLineColor(lineId, value, origin));
}

/* ------------------------------- snippets ------------------------------ */

const SNIPPETS = {
  "btn-section":
    "    subgraph new_section [New Section]\n" +
    "        node1[Node 1]\n" +
    "    end\n",
  "btn-line": "%%metro line: new_line | New Line\n",
  "btn-edge": "    node_a -->|line_id| node_b\n",
};

function insertSnippet(id) {
  const text = SNIPPETS[id];
  editor.replaceSelection(text);
  editor.focus();
  doRender();
}

/* --------------------------- graphical editing ------------------------- */

// The .mmd text stays the single source of truth: every graphical action is
// translated into a surgical text edit and the map is re-rendered. Selection is
// re-derived by id after each render because the SVG innerHTML is replaced
// wholesale, so element references never survive a render.

let editMode = "select"; // "select" | "add-station" | "add-edge" | "free-edit"
let selection = null; // { kind: "station" | "section" | "line", id }
let pendingSource = null; // source station id chosen in connect mode

const ID_PART = "[A-Za-z0-9_]+";
const ARROW = "(?:--+>|--+|==+>|-\\.->)";
const SHAPE =
  "(?:\\[\\[[^\\]]*\\]\\]|\\(\\([^)]*\\)\\)|\\(\\[[^\\]]*\\]\\)|\\[[^\\]]*\\]|\\([^)]*\\)|\\{[^}]*\\})";
const EDGE_RE = new RegExp(
  "^(\\s*)(" +
    ID_PART +
    ")\\s*" +
    SHAPE +
    "?\\s*" +
    ARROW +
    "\\s*\\|([^|]*)\\|\\s*(" +
    ID_PART +
    ")",
);
const BARE_DECL_RE = new RegExp("^\\s*(" + ID_PART + ")\\s*$");

function escapeRe(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
function cssEsc(s) {
  return window.CSS && CSS.escape ? CSS.escape(s) : s;
}

/* ----------------------------- text parsing --------------------------- */

function docLines() {
  return editor.getValue().split("\n");
}

function parseEdges() {
  const out = [];
  docLines().forEach((line, n) => {
    const m = line.match(EDGE_RE);
    if (!m) return;
    out.push({
      lineNo: n,
      src: m[2],
      tgt: m[4],
      lines: m[3]
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean),
    });
  });
  return out;
}

// Depth-aware subgraph blocks: [{ id, name, start, end }] (end = the `end` line).
function sectionBlocks(lines = docLines()) {
  const stack = [];
  const blocks = [];
  lines.forEach((line, n) => {
    const open = line.match(
      /^\s*subgraph\s+("[^"]*"|[A-Za-z0-9_]+)\s*(?:\[(.*)\])?/,
    );
    if (open) {
      const id = open[1].startsWith('"') ? open[1].slice(1, -1) : open[1];
      stack.push({ id, name: open[2] != null ? open[2] : id, start: n });
      return;
    }
    if (/^\s*end\s*$/.test(line) && stack.length) {
      const b = stack.pop();
      b.end = n;
      blocks.push(b);
    }
  });
  return blocks;
}

function findSectionBlock(id) {
  return sectionBlocks().find((b) => b.id === id) || null;
}

const STATION_DECL_RE = new RegExp(
  "^(\\s*(" + ID_PART + ")\\s*)([[({].*[\\])}])(\\s*)$",
);
// Delimiters two characters wide, as the parser reads them.
const TWO_CHAR_OPENS = ["([", "[[", "(("];
const CLOSERS = { "[": "]", "(": ")", "{": "}" };
// Edge tokens end a node and start an edge, so a label never holds one.
const EDGE_SYMBOLS = { "-->": "→", "==>": "⇒", "---": "—" };
const EDGE_TOKEN = new RegExp(Object.keys(EDGE_SYMBOLS).join("|"), "g");

function delimiterWidth(text) {
  return TWO_CHAR_OPENS.includes(text.slice(0, 2)) ? 2 : 1;
}

// `id[label]` split around its label, or null for any other line (an edge
// line, or one the parser would drop, included).
function splitStationDecl(line) {
  const m = line.match(STATION_DECL_RE);
  if (!m) return null;
  const width = delimiterWidth(m[3]);
  const open = m[3].slice(0, width);
  const close = m[3].slice(-width);
  const label = m[3].slice(width, -width);
  const paired = [...open]
    .reverse()
    .map((c) => CLOSERS[c])
    .join("");
  if (close !== paired || !label || label.match(EDGE_TOKEN)) return null;
  return { head: m[1], id: m[2], open, label, close, tail: m[4] };
}

// `open` + label + `close`, as braces when the label's own edge brackets
// would read as part of the delimiters; the parser keeps no shape.
function shapedLabel(open, label, close) {
  const text = open + label + close;
  return text.slice(delimiterWidth(text), -delimiterWidth(text)) === label
    ? text
    : `{${label}}`;
}

// The id a line declares on its own (`id` or `id[label]`), or null.
function standaloneDeclId(line) {
  const decl = splitStationDecl(line);
  if (decl) return decl.id;
  return line.match(BARE_DECL_RE)?.[1] ?? null;
}

// Mirrors the parser's `edge: NAME SHAPE? ARROW EDGELABEL? NAME SHAPE?`: a
// shape's text may hold its own closing bracket but never an arrow. Chains,
// `-.->`, trailing text and invalid ids are dropped by the parser, so they
// match nothing here and declare nothing.
const EDGE_ID = "[A-Za-z_][A-Za-z0-9_]*";
const EDGE_SHAPE_INNER = "(?:(?!-->|---|==>).)+";
const EDGE_SHAPE = `(?:\\(\\[${EDGE_SHAPE_INNER}\\]\\)|\\[\\[${EDGE_SHAPE_INNER}\\]\\]|\\(\\(${EDGE_SHAPE_INNER}\\)\\)|\\[${EDGE_SHAPE_INNER}\\]|\\(${EDGE_SHAPE_INNER}\\)|\\{${EDGE_SHAPE_INNER}\\})`;
const EDGE_LINE_RE = new RegExp(
  `^\\s*(${EDGE_ID})\\s*(${EDGE_SHAPE})?\\s*(?:-->|---|==>)\\s*(?:\\|[^|\\n]*\\|)?\\s*(${EDGE_ID})\\s*(${EDGE_SHAPE})?\\s*$`,
);

// The `id[label]` text of each shaped endpoint of an edge line the parser
// accepts.
function edgeEndpoints(line) {
  const m = line.match(EDGE_LINE_RE);
  if (!m) return [];
  return [
    [m[1], m[2]],
    [m[3], m[4]],
  ]
    .filter(([, shape]) => shape)
    .map(([id, shape]) => ({ id, text: id + shape }));
}

// Every declaration of station `id`, in source order: a line of its own, or
// an edge line that labels it. The parser takes the last as the label, a
// bare one resetting it to the id. Comments declare nothing.
function stationDecls(id) {
  const found = [];
  docLines().forEach((line, n) => {
    if (/^\s*%%/.test(line)) return;
    if (standaloneDeclId(line) === id) found.push({ n, inline: false });
    else {
      const end = edgeEndpoints(line).find((e) => e.id === id);
      if (end) found.push({ n, inline: true, part: end.text });
    }
  });
  return found;
}

// The line that labels station `id`, or null when that is an edge line,
// which has no line of its own to edit.
function editableStationDecl(id) {
  const last = stationDecls(id).at(-1);
  return last && !last.inline ? last.n : null;
}

// The label the parser gives station `id`: its last declaration's, or the id
// when that declaration is bare.
function stationLabel(id) {
  const last = stationDecls(id).at(-1);
  if (!last) return id;
  const decl = splitStationDecl(
    last.inline ? last.part : editor.getLine(last.n),
  );
  return decl ? decl.label.trim() : id;
}

function existingIds() {
  const ids = new Set();
  sectionBlocks().forEach((b) => ids.add(b.id));
  parseEdges().forEach((e) => {
    ids.add(e.src);
    ids.add(e.tgt);
  });
  parseLineDefs().forEach((d) => ids.add(d.id));
  docLines().forEach((line) => {
    const id = standaloneDeclId(line) ?? textIdOf(line);
    if (id) ids.add(id);
  });
  return ids;
}

function uniqueId(prefix) {
  const ids = existingIds();
  let i = 1;
  while (ids.has(prefix + i)) i++;
  return prefix + i;
}

function findEdgeLineNo(src, tgt, line) {
  const e = parseEdges().find(
    (x) => x.src === src && x.tgt === tgt && x.lines.includes(line),
  );
  return e ? e.lineNo : -1;
}

// A drawn route names its edge through data-route-id, whose geometry entry
// gives the real stations at either end (through any ports and junctions).
// Without geometry, a clicked segment is mapped back to an edge by matching its
// own endpoints to the manifest's station centres, which resolves only when
// both ends sit on a station; otherwise the whole line is selected.
let _manifestText = "";
let _manifestValue = null;
function currentManifest() {
  const node = el("preview").querySelector("#diagram-manifest");
  const text = node ? node.textContent || "" : "";
  if (text !== _manifestText) {
    _manifestText = text;
    try {
      _manifestValue = JSON.parse(text);
    } catch (_) {
      _manifestValue = null;
    }
  }
  return _manifestValue;
}

function elementEndpoints(elm) {
  if (elm.tagName.toLowerCase() === "line") {
    return [
      [+elm.getAttribute("x1"), +elm.getAttribute("y1")],
      [+elm.getAttribute("x2"), +elm.getAttribute("y2")],
    ];
  }
  const nums = (elm.getAttribute("d") || "").match(/-?\d+(?:\.\d+)?/g);
  if (!nums || nums.length < 4) return null;
  return [nums.slice(0, 2).map(Number), nums.slice(-2).map(Number)];
}

function nearestStation(pt, tol) {
  const manifest = currentManifest();
  if (!manifest || !manifest.nodes) return null;
  let best = null;
  let bestSq = tol * tol;
  for (const node of manifest.nodes) {
    const dx = node.x - pt[0];
    const dy = node.y - pt[1];
    const sq = dx * dx + dy * dy;
    if (sq <= bestSq) {
      bestSq = sq;
      best = node.id;
    }
  }
  return best;
}

function resolveEdge(elm, lineId) {
  const route =
    lastGeometry && lastGeometry.routes[elm.getAttribute("data-route-id")];
  if (route && findEdgeLineNo(route.from, route.to, lineId) >= 0)
    return { src: route.from, tgt: route.to, line: lineId };
  const ends = elementEndpoints(elm);
  if (!ends) return null;
  const a = nearestStation(ends[0], 18);
  const b = nearestStation(ends[1], 18);
  if (!a || !b || a === b) return null;
  const edge = parseEdges().find(
    (e) =>
      e.lines.includes(lineId) &&
      ((e.src === a && e.tgt === b) || (e.src === b && e.tgt === a)),
  );
  return edge ? { src: edge.src, tgt: edge.tgt, line: lineId } : null;
}

// Which section block (if any) references a node id, used to decide whether a
// new edge lives inside a section or in the inter-section block.
function sectionOf(id) {
  const lines = docLines();
  const re = new RegExp("\\b" + escapeRe(id) + "\\b");
  return (
    sectionBlocks().find((b) => {
      for (let n = b.start; n <= b.end; n++) if (re.test(lines[n])) return true;
      return false;
    }) || null
  );
}

/* ---------------------------- text mutations -------------------------- */

// A graphical edit is one CodeMirror operation, so it is one undo step
// however many lines it touches.
function asOneEdit(fn) {
  return (...args) => editor.operation(() => fn(...args));
}

// `origin` groups writes into one CodeMirror undo step ("*" prefix).
function replaceLine(n, text, origin) {
  editor.replaceRange(
    text,
    { line: n, ch: 0 },
    { line: n, ch: editor.getLine(n).length },
    origin,
  );
}

function insertLineAt(n, text, origin) {
  editor.replaceRange(text + "\n", { line: n, ch: 0 }, undefined, origin);
}

function removeLines(indices, origin) {
  [...new Set(indices)]
    .sort((a, b) => b - a)
    .forEach((n) =>
      editor.replaceRange(
        "",
        { line: n, ch: 0 },
        { line: n + 1, ch: 0 },
        origin,
      ),
    );
}

const addStationToSection = asOneEdit(
  function addStationToSection(sectionId, label) {
    const block = findSectionBlock(sectionId);
    if (!block) return null;
    const id = uniqueId("node");
    insertLineAt(
      block.end,
      "        " + id + "[" + (label || "New node") + "]",
    );
    doRender();
    setSelection({ kind: "station", id });
    return id;
  },
);

const addSection = asOneEdit(function addSection(name) {
  const id = uniqueId("section");
  const nodeId = uniqueId("node");
  const lines = docLines();
  const blocks = sectionBlocks();
  let at;
  if (blocks.length) {
    at = Math.max(...blocks.map((b) => b.end)) + 1;
  } else {
    const g = lines.findIndex((l) => /^\s*graph\b/.test(l));
    at = g >= 0 ? g + 1 : lines.length;
  }
  editor.replaceRange(
    "    subgraph " +
      id +
      " [" +
      (name || "New Section") +
      "]\n" +
      "        " +
      nodeId +
      "[New node]\n" +
      "    end\n",
    { line: at, ch: 0 },
  );
  doRender();
  setSelection({ kind: "section", id });
  return id;
});

const connect = asOneEdit(function connect(src, tgt, line) {
  if (!src || !tgt || !line || src === tgt) return false;
  const bs = sectionOf(src);
  const bt = sectionOf(tgt);
  if (bs && bt && bs.id === bt.id) {
    insertLineAt(bs.end, "        " + src + " -->|" + line + "| " + tgt);
  } else {
    const last = editor.lineCount() - 1;
    const tail = editor.getLine(last);
    const lead = tail.trim() === "" ? "" : "\n";
    editor.replaceRange(
      lead + "    " + src + " -->|" + line + "| " + tgt + "\n",
      {
        line: last,
        ch: tail.length,
      },
    );
  }
  doRender();
  return true;
});

const reassignEdgeLine = asOneEdit(function reassignEdgeLine(lineNo, newLine) {
  const text = editor.getLine(lineNo);
  if (text == null) return;
  replaceLine(
    lineNo,
    text.replace(/\|([^|]*)\|/, () => `|${newLine}|`),
  );
  doRender();
});

const renameStation = asOneEdit(function renameStation(id, text) {
  const n = editableStationDecl(id);
  if (n == null) return false;
  const label = text.replace(EDGE_TOKEN, (token) => EDGE_SYMBOLS[token]);
  const line = editor.getLine(n);
  const shaped = splitStationDecl(line);
  replaceLine(
    n,
    shaped
      ? shaped.head +
          shapedLabel(shaped.open, label, shaped.close) +
          shaped.tail
      : line.replace(
          new RegExp(`^(\\s*${ID_PART})\\s*$`),
          (_, head) => head + shapedLabel("[", label, "]"),
        ),
  );
  doRender();
  return true;
});

function renameTitle(title) {
  setDirective("title", title);
  doRender();
}

const renameSection = asOneEdit(function renameSection(id, name) {
  const b = findSectionBlock(id);
  if (!b) return false;
  const line = editor.getLine(b.start);
  replaceLine(
    b.start,
    /\[.*\]\s*$/.test(line)
      ? line.replace(/\[.*\]\s*$/, () => `[${name}]`)
      : line.replace(
          /(subgraph\s+(?:"[^"]*"|[A-Za-z0-9_]+))\s*$/,
          (_, head) => `${head} [${name}]`,
        ),
  );
  doRender();
  return true;
});

// col === null removes the grid directive (back to auto placement).
function writeSectionGrid(id, col, row, rowspan = 1, colspan = 1) {
  const lines = docLines();
  const idx = lines.findIndex((l) =>
    new RegExp("^\\s*%%metro\\s+grid:\\s*" + escapeRe(id) + "\\s*\\|").test(l),
  );
  const spans =
    Number(rowspan) > 1 || Number(colspan) > 1
      ? "," + rowspan + "," + colspan
      : "";
  const directive = "%%metro grid: " + id + " | " + col + "," + row + spans;
  if (col === null) {
    if (idx >= 0) removeLines([idx]);
  } else if (idx >= 0) {
    replaceLine(idx, directive);
  } else {
    const directives = lines
      .map((l, i) => (/^\s*%%metro\b/.test(l) ? i : -1))
      .filter((i) => i >= 0);
    const at = directives.length ? Math.max(...directives) + 1 : 0;
    insertLineAt(at, directive);
  }
}

const setSectionGrid = asOneEdit(function setSectionGrid(
  id,
  col,
  row,
  rowspan = 1,
  colspan = 1,
) {
  writeSectionGrid(id, col, row, rowspan, colspan);
  doRender();
});

function editKey(edit) {
  return `${edit.op} ${editTarget(edit)}`;
}

// Each section's drawn and source-fixed flow direction, the skipped edits
// and the drawn geometry as of the last render with nothing newer queued,
// for the same map (keyed by its stations).
let settledLayout = null;

// Each section's `%%metro direction:` in *source*, or null where the engine
// infers it.
function fixedDirections(source) {
  const lines = source.split("\n");
  return Object.fromEntries(
    sectionBlocks(lines).map((b) => {
      const n = sectionDirectionLine(b, lines);
      return [
        b.id,
        n < 0 ? null : lines[n].match(DIRECTION_RE)[1].toUpperCase(),
      ];
    }),
  );
}

function layoutSnapshot(geo, report, source) {
  return {
    map: Object.keys(geo.stations || {})
      .sort()
      .join(" "),
    directions: Object.fromEntries(
      Object.entries(geo.sections || {}).map(([id, s]) => [id, s.direction]),
    ),
    fixed: fixedDirections(source),
    skipped: new Set(report.skipped.map((s) => editKey(s.edit))),
    geo,
  };
}

// A section's drawn geometry, for laying it out again in another direction.
function sectionLayout(geo, id) {
  const pick = (table) =>
    Object.fromEntries(
      Object.entries(geo[table] || {}).filter(([, n]) => n.section === id),
    );
  const stations = pick("stations");
  const junctions = pick("junctions");
  const ports = pick("ports");
  const inside = (nid) => nid in stations || nid in junctions || nid in ports;
  return {
    direction: geo.sections[id].direction,
    stations,
    junctions,
    ports,
    routes: Object.fromEntries(
      Object.entries(geo.routes || {}).filter(
        ([, r]) => inside(r.source) && inside(r.target),
      ),
    ),
  };
}

// What a direction change does to the hand edits. Only a change to the
// source's directive turns a section by hand; an inferred direction that
// shifts with the rest of the map is the engine's own layout. Edits the turn
// left with no target go; each turned section is laid out as its old drawing
// turned into the new direction (`reorient_section`), which replaces the
// edits that shaped it.
function turnedLayout(before, now) {
  const none = { stale: [], gestures: [] };
  if (!before || before.map !== now.map) return none;
  const turned = Object.keys(now.directions).filter(
    (id) =>
      id in before.directions &&
      before.directions[id] !== now.directions[id] &&
      before.fixed[id] !== now.fixed[id],
  );
  if (!turned.length) return none;
  return {
    stale: freeEdits.filter(
      (e) => now.skipped.has(editKey(e)) && !before.skipped.has(editKey(e)),
    ),
    gestures: turned.map((id) => ({
      op: "reorient_section",
      section: id,
      layout: sectionLayout(before.geo, id),
    })),
  };
}

const DIRECTION_RE = /^\s*%%metro\s+direction:\s*(\S*)/;

// The `%%metro direction:` line inside a section's subgraph, or -1.
function sectionDirectionLine(block, lines = docLines()) {
  for (let n = block.start + 1; n < block.end; n++)
    if (DIRECTION_RE.test(lines[n])) return n;
  return -1;
}

function sectionDirection(id) {
  const block = findSectionBlock(id);
  const n = block ? sectionDirectionLine(block) : -1;
  return n < 0 ? null : docLines()[n].match(DIRECTION_RE)[1].toUpperCase();
}

// Set a section's flow direction in the source, or drop the directive so
// the engine infers it again (`dir` null).
const setSectionDirection = asOneEdit(function setSectionDirection(id, dir) {
  const block = findSectionBlock(id);
  if (!block) return;
  const n = sectionDirectionLine(block);
  if (!dir) {
    if (n >= 0) removeLines([n]);
  } else if (n >= 0) {
    const indent = (docLines()[n].match(/^\s*/) || [""])[0];
    replaceLine(n, `${indent}%%metro direction: ${dir}`);
  } else {
    const next = docLines()[block.start + 1] || "";
    const indent = /^\s*end\b/.test(next)
      ? "        "
      : (next.match(/^\s*/) || [""])[0] || "        ";
    insertLineAt(block.start + 1, `${indent}%%metro direction: ${dir}`);
  }
  doRender();
});

// A picker for a section's flow direction: Auto (as the engine infers it,
// named in brackets) or one the source fixes.
function directionControl(id) {
  const select = document.createElement("select");
  const drawn = lastGeometry?.sections?.[id]?.direction;
  const fixed = sectionDirection(id);
  [
    ["", drawn ? `Auto (${drawn})` : "Auto"],
    ["LR", "LR, left to right"],
    ["RL", "RL, right to left"],
    ["TB", "TB, top to bottom"],
    ["BT", "BT, bottom to top"],
  ].forEach(([value, text]) => {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = text;
    if (value === (fixed || "")) opt.selected = true;
    select.append(opt);
  });
  select.addEventListener("change", () =>
    setSectionDirection(id, select.value || null),
  );
  return select;
}

const deleteStation = asOneEdit(function deleteStation(id) {
  const remove = new Set();
  stationDecls(id).forEach((d) => d.inline || remove.add(d.n));
  parseEdges().forEach((e) => {
    if (e.src === id || e.tgt === id) remove.add(e.lineNo);
  });
  processLinkLines(id).forEach((n) => remove.add(n));
  removeLines([...remove]);
  doRender();
  clearSelection();
});

// The `%%metro process:` lines that tie a station to a process: every one,
// or those with one pattern.
function processLinkLines(id, pattern = null) {
  const re = /^\s*%%metro\s+process:\s*([^|]*?)\s*\|\s*(.*?)\s*$/;
  return docLines().flatMap((line, n) => {
    const m = line.match(re);
    return m && m[1] === id && (pattern === null || m[2] === pattern)
      ? [n]
      : [];
  });
}

const deleteEdge = asOneEdit(function deleteEdge(lineNo) {
  removeLines([lineNo]);
  doRender();
});

const deleteSection = asOneEdit(function deleteSection(id) {
  const b = findSectionBlock(id);
  if (!b) return;
  const lines = docLines();
  const remove = new Set();
  for (let n = b.start; n <= b.end; n++) remove.add(n);
  const inside = new Set();
  for (let n = b.start + 1; n < b.end; n++) {
    const declared = standaloneDeclId(lines[n]);
    if (declared) inside.add(declared);
  }
  parseEdges().forEach((e) => {
    if (e.lineNo > b.start && e.lineNo < b.end) {
      inside.add(e.src);
      inside.add(e.tgt);
    }
  });
  parseEdges().forEach((e) => {
    if (
      (e.lineNo < b.start || e.lineNo > b.end) &&
      (inside.has(e.src) || inside.has(e.tgt))
    )
      remove.add(e.lineNo);
  });
  removeLines([...remove]);
  doRender();
  clearSelection();
});

// Splice a new station into an edge: src -->|L| tgt becomes src -->|L| new and
// new -->|L| tgt. When both ends share a section the new node is declared there
// (for a friendly label); otherwise the edge is inter-section and the node is
// left to its edge-implied placement.
const splitEdge = asOneEdit(function splitEdge(src, tgt, line) {
  const lineNo = findEdgeLineNo(src, tgt, line);
  if (lineNo < 0) return;
  const text = editor.getLine(lineNo);
  const indent = (text.match(/^\s*/) || [""])[0];
  // Reuse the edge's full line token so a multi-line edge keeps every line.
  const token = (text.match(/\|([^|]*)\|/) || [null, line])[1];
  const newId = uniqueId("node");
  const bs = sectionOf(src);
  const bt = sectionOf(tgt);
  replaceLine(lineNo, indent + src + " -->|" + token + "| " + newId);
  insertLineAt(lineNo + 1, indent + newId + " -->|" + token + "| " + tgt);
  if (bs && bt && bs.id === bt.id) {
    const block = findSectionBlock(bs.id);
    if (block) insertLineAt(block.start + 1, "        " + newId + "[New node]");
  }
  doRender();
  setSelection({ kind: "station", id: newId });
});

/* ------------------------------ selection ----------------------------- */

function selectorFor(sel) {
  if (!sel) return null;
  if (sel.kind === "station")
    return '[data-station-id="' + cssEsc(sel.id) + '"]';
  if (sel.kind === "section")
    return (
      'rect.nf-metro-section-box[data-section-id="' + cssEsc(sel.id) + '"]'
    );
  if (sel.kind === "line") return '[data-line-id="' + cssEsc(sel.id) + '"]';
  return null;
}

function setSelection(sel) {
  selection = sel;
  selectedText = null;
  highlightSelection();
  renderPropPanel();
  if (sel && sel.kind === "station") jumpToStation(sel.id);
}

function clearSelection() {
  selection = null;
  selectedText = null;
  pendingSource = null;
  highlightSelection();
  renderPropPanel();
}

// Drop a selection whose element no longer exists in the freshly drawn SVG
// (after a delete, or loading a different map), so the panel never goes stale.
function reapplySelection() {
  if (selectedText && !textDef(selectedText)) selectedText = null;
  if (selection) {
    if (selection.kind === "edge") {
      if (findEdgeLineNo(selection.src, selection.tgt, selection.line) < 0)
        selection = null;
    } else {
      const sel = selectorFor(selection);
      if (sel && !el("preview").querySelector(sel)) selection = null;
    }
  }
  highlightSelection();
  // Free edit refreshes the panel once its geometry is in (onFreeEditRender).
  if (editMode !== "free-edit") renderPropPanel();
}

function highlightSelection() {
  const preview = el("preview");
  preview
    .querySelectorAll(".nfm-edge-src")
    .forEach((n) => n.classList.remove("nfm-edge-src"));
  if (pendingSource) {
    preview
      .querySelectorAll('[data-station-id="' + cssEsc(pendingSource) + '"]')
      .forEach((n) => n.classList.add("nfm-edge-src"));
  }
  preview
    .querySelectorAll(".nfm-touch-drag")
    .forEach((n) => n.classList.remove("nfm-touch-drag"));
  if (editMode === "select" && selection?.kind === "section") {
    preview
      .querySelectorAll(`[data-section-id="${cssEsc(selection.id)}"]`)
      .forEach((n) => n.classList.add("nfm-touch-drag"));
  }
  drawOverlay();
}

function jumpToStation(id) {
  const n = stationDecls(id).at(-1)?.n;
  if (n == null) return;
  editor.setCursor({ line: n, ch: editor.getLine(n).length });
  editor.scrollIntoView({ line: n, ch: 0 }, 60);
}

/* ---------------------------- mode + clicks --------------------------- */

function setMode(mode) {
  editMode = mode;
  if (mode !== "select" && mode !== "free-edit") selectedText = null;
  pendingSource = null;
  closeLinePicker();
  document
    .querySelectorAll(".mode-btn")
    .forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.mode === mode)),
    );
  const preview = el("preview");
  preview.classList.toggle("mode-add-station", mode === "add-station");
  preview.classList.toggle("mode-add-edge", mode === "add-edge");
  preview.classList.toggle("mode-free-edit", mode === "free-edit");
  el("free-edit-bar").classList.toggle("hidden", mode !== "free-edit");
  syncSourceForFreeEdit(mode);
  if (mode !== "free-edit" && engineView) setEngineView(false);
  if (mode === "free-edit") {
    if (selection) freeSelected = freeSelectionFrom(selection);
    selection = null;
  } else {
    if (freeSelected.length) selection = selectionFromFree(primarySelection());
    freeSelected = [];
  }
  highlightSelection();
  renderPropPanel();
  updateFreeEditStatus();
  setEditHint(MODE_HINTS[mode]);
}

// Stations and sections are the same targets in both modes, and a free-edit
// route is a source edge, so a selection carries across a mode switch.
function freeSelectionFrom(sel) {
  const geo = lastGeometry;
  if (!geo) return [];
  if (sel.kind === "station" && geo.stations[sel.id]) return [sel];
  if (sel.kind === "section" && geo.sections[sel.id]) return [sel];
  if (sel.kind === "edge" && sel.route && geo.routes[sel.route])
    return [{ kind: "route", id: sel.route }];
  return [];
}

function selectionFromFree(sel) {
  if (!sel) return null;
  if (sel.kind === "station" || sel.kind === "section") return sel;
  const route = sel.kind === "route" && lastGeometry?.routes[sel.id];
  if (!route || findEdgeLineNo(route.from, route.to, route.line) < 0)
    return null;
  return {
    kind: "edge",
    src: route.from,
    tgt: route.to,
    line: route.line,
    route: sel.id,
  };
}

// A short prompt under the toolbar; the full explanation of each mode is in
// the help dialog (MODE_HELP).
const MODE_HINTS = {
  select: "",
  "add-station": "Click a section to add a station.",
  "add-edge": "Click a source station, then a target.",
  "free-edit": "",
};

const TEXT_HELP = [
  "Add text, then click the map (or drag to set the wrap width) to place a text box; type into it straight away.",
  "Drag a text box to move it, its side handles to change the wrap width; double-click or Enter edits its text; Delete removes it. Each change rewrites its %%metro text: line.",
];

const MODE_HELP = [
  [
    "select",
    "Select",
    [
      "Click a station, line, edge or section to see and edit its properties.",
      "Drag a section onto another grid cell to move it; this writes a %%metro grid: line.",
      "Drag a selected section's right or bottom edge to make it span more cells.",
      "Double-click a station label, section name, legend entry or the title to rename it on the map; Enter saves and Escape cancels.",
      "Cmd/Ctrl+Z undoes a source change; Escape clears the selection.",
      ...TEXT_HELP,
    ],
  ],
  ["add-station", "Add station", ["Click a section to add a station to it."]],
  [
    "add-edge",
    "Connect",
    ["Click a source station, then a target, and pick the line."],
  ],
  [
    "free-edit",
    "Free edit",
    [
      "Moves the drawn map by hand; the source does not change.",
      "Drag inside a section to move it with its content, or its border to resize it.",
      "Drag stations, ports, junctions, the legend, a standalone logo or any line to move that stretch.",
      "Click the legend or the logo for its panel: its layout and size, the logo's place, scale and image. Drag an edge or corner handle of the legend to resize it, and its entries flow to fit; drag a corner handle of the logo to resize it.",
      "Dragging a bundled line moves the whole bundle; hold Cmd/Ctrl for one line.",
      "Moves snap to half a station step, onto straight lines and onto other sections' edges; hold Alt to move freely.",
      "Shift-click or Shift-drag to select several; arrow keys nudge the selection.",
      "Click a route for its bends and lane order.",
      "Double-click drawn text to rename it in the source.",
      "Cmd/Ctrl+Z undoes a hand edit and Cmd/Ctrl+Shift+Z redoes it.",
      "Engine layout (or the E key) flips to the layout without your hand edits and back; the edits are kept.",
      ...TEXT_HELP,
    ],
  ],
];

function openHelp() {
  const body = el("help-body");
  body.textContent = "";
  const order = [...MODE_HELP].sort(
    (a, b) => (b[0] === editMode) - (a[0] === editMode),
  );
  for (const [, title, items] of order) {
    const heading = document.createElement("h3");
    heading.textContent = title;
    const list = document.createElement("ul");
    for (const item of items) {
      const entry = document.createElement("li");
      entry.textContent = item;
      list.append(entry);
    }
    body.append(heading, list);
  }
  openDialog("help-modal", "help-close");
}

function closeHelp() {
  closeDialog("help-modal");
}

function setEditHint(text) {
  el("edit-hint").textContent = text;
  el("edit-hint").classList.toggle("hidden", !text);
}

function hitTest(target) {
  const station = target.closest("[data-station-id]");
  if (station)
    return { kind: "station", id: station.getAttribute("data-station-id") };
  const line = target.closest("[data-line-id]");
  if (line) return { kind: "line", id: line.getAttribute("data-line-id") };
  const section = target.closest("[data-section-id]");
  if (section)
    return { kind: "section", id: section.getAttribute("data-section-id") };
  return null;
}

function onPreviewClick(e) {
  if (suppressNextClick) {
    suppressNextClick = false;
    return;
  }
  const svg = previewSvg();
  if (placingText && svg) {
    const p = svgPoint(svg, e);
    applyTextDrop({ add: true, ...placedBox(p, p) });
    return;
  }
  const text = textTarget(e.target);
  if (text) {
    selectText(text.id);
    if (e.detail >= 2 && text.kind === "text") openInlineText(text.id);
    return;
  }
  if (editMode === "free-edit") {
    onFreeEditClick(e);
    return;
  }
  const hit = hitTest(e.target);
  if (editMode === "add-station") {
    if (hit && hit.kind === "section") addStationToSection(hit.id);
    else toast("Click a section to add a station.");
    return;
  }
  if (editMode === "add-edge") {
    if (!hit || hit.kind !== "station") {
      toast("Click a station.");
      return;
    }
    if (!pendingSource) {
      pendingSource = hit.id;
      highlightSelection();
      setEditHint("Source: " + hit.id + ". Now click the target station.");
      return;
    }
    if (hit.id === pendingSource) {
      toast("Pick a different target station.");
      return;
    }
    openLinePicker(e, pendingSource, hit.id);
    return;
  }
  // Select mode: a station or section selects directly; a route resolves to a
  // specific edge when its endpoints sit on stations, else selects the line.
  const stationEl = e.target.closest("[data-station-id]");
  if (stationEl) {
    setSelection({
      kind: "station",
      id: stationEl.getAttribute("data-station-id"),
    });
    return;
  }
  const lineEl = e.target.closest("[data-line-id]");
  if (lineEl) {
    const lineId = lineEl.getAttribute("data-line-id");
    const edge = resolveEdge(lineEl, lineId);
    if (edge) {
      setSelection({
        kind: "edge",
        src: edge.src,
        tgt: edge.tgt,
        line: edge.line,
        route: lineEl.getAttribute("data-route-id"),
      });
    } else {
      setSelection({ kind: "line", id: lineId });
    }
    return;
  }
  const sectionEl = e.target.closest("[data-section-id]");
  if (sectionEl) {
    setSelection({
      kind: "section",
      id: sectionEl.getAttribute("data-section-id"),
    });
    return;
  }
  clearSelection();
}

/* ----------------------------- line picker ---------------------------- */

function openLinePicker(e, src, tgt) {
  const defs = parseLineDefs();
  if (!defs.length) {
    toast("Define a line first with + Line.");
    return;
  }
  const picker = el("line-picker");
  pickerReturnFocus = document.activeElement;
  picker.textContent = "";
  const title = document.createElement("div");
  title.id = "line-picker-title";
  title.className = "picker-title";
  title.textContent = "Connect " + src + " → " + tgt + " on:";
  picker.append(title);
  defs.forEach((d) => {
    const b = document.createElement("button");
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.background = swatchColor(d);
    const name = document.createElement("span");
    name.textContent = d.id;
    b.append(dot, name);
    b.addEventListener("click", () => {
      connect(src, tgt, d.id);
      closeLinePicker();
      pendingSource = null;
      highlightSelection();
      setEditHint("Click a source station, then a target.");
    });
    picker.append(b);
  });
  const at = (v, room, size) => Math.max(8, Math.min(v, room - size - 8));
  picker.style.left = at(e.clientX, innerWidth, 168) + "px";
  picker.style.top = at(e.clientY, innerHeight, 40 + 32 * defs.length) + "px";
  if (!linePickerOpen()) picker.showPopover();
  picker.querySelector("button")?.focus();
}

let pickerReturnFocus = null;

function linePickerOpen() {
  return el("line-picker").matches(":popover-open");
}

function closeLinePicker() {
  if (!linePickerOpen()) return;
  const picker = el("line-picker");
  const hadFocus = picker.contains(document.activeElement);
  picker.hidePopover();
  if (hadFocus && pickerReturnFocus?.isConnected) pickerReturnFocus.focus();
  pickerReturnFocus = null;
}

// Arrow keys move between the picker's lines; Enter or Space picks one.
function onLinePickerKey(e) {
  const buttons = [...el("line-picker").querySelectorAll("button")];
  const at = buttons.indexOf(document.activeElement);
  const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
  if (!step || !buttons.length) return;
  e.preventDefault();
  buttons[(at + step + buttons.length) % buttons.length].focus();
}

/* --------------------------- property panel --------------------------- */

function propRow(labelText, control) {
  const row = document.createElement("div");
  row.className = "prop-row";
  const label = document.createElement("label");
  label.textContent = labelText;
  row.append(label, control);
  return row;
}

function textControl(value, onCommit) {
  const input = document.createElement("input");
  input.type = "text";
  input.value = value;
  const commit = () => onCommit(input.value);
  input.addEventListener("change", commit);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      commit();
      input.blur();
    }
  });
  return input;
}

function deleteControl(text, onClick) {
  const button = document.createElement("button");
  button.className = "prop-delete";
  button.textContent = text;
  button.addEventListener("click", onClick);
  return button;
}

function actionControl(text, onClick) {
  const button = document.createElement("button");
  button.className = "prop-action";
  button.textContent = text;
  button.addEventListener("click", onClick);
  return button;
}

function idRow(text) {
  const row = document.createElement("div");
  row.className = "prop-row";
  const label = document.createElement("label");
  label.textContent = text;
  row.append(label);
  return row;
}

function renderPropPanel() {
  const panel = el("prop-panel");
  const body = el("prop-body");
  const free = editMode === "free-edit";
  const selected =
    Boolean(selectedText) ||
    (free ? freeSelected.length > 0 : Boolean(selection));
  const showMap = !selected && mapSettingsOpen;
  panel.classList.toggle("hidden", !selected && !showMap);
  panel.classList.toggle("map-mode", showMap);
  el("map-settings").classList.toggle("hidden", !showMap);
  el("hand-edit-settings").classList.toggle(
    "hidden",
    !free && !freeEdits.length,
  );
  const fresh = document.createElement("div");
  if (showMap) {
    el("prop-kind").textContent = "Map";
  } else if (selectedText) {
    el("prop-kind").textContent = "text";
    renderTextProps(fresh, selectedText);
  } else if (selected && free) {
    el("prop-kind").textContent =
      freeSelected.length > 1 ? "selection" : primarySelection().kind;
    renderFreeProps(fresh);
  } else if (selected) {
    el("prop-kind").textContent = selection.kind;
    if (selection.kind === "station") renderStationProps(fresh, selection.id);
    else if (selection.kind === "section")
      renderSectionProps(fresh, selection.id);
    else if (selection.kind === "line") renderLineProps(fresh, selection.id);
    else if (selection.kind === "edge") renderEdgeProps(fresh, selection);
  }
  // The same selection is patched in place, so a render never takes focus
  // or a half-typed value from the panel; a new selection starts afresh.
  const key = JSON.stringify([
    free,
    showMap,
    selectedText || (free ? freeSelected : selection),
  ]);
  if (key === panelKey) patchChildren(body, fresh);
  else body.replaceChildren(...fresh.childNodes);
  panelKey = key;
  restoreLaneFocus(body);
}

let panelKey = null;

// Gives `container` the children of `fresh`. When both have the same shape
// (tags, input types, child counts) the existing nodes stay and only their
// attributes, text and values change, so focus, an open colour picker and
// a half-typed value survive; the focused control's value is never
// overwritten. Panel handlers therefore read the state they act on when
// they fire, not from closures over the render that built them. A changed
// shape replaces the children, carrying focus and a typed value over to the
// control in the same place.
function patchChildren(container, fresh) {
  if (sameShape(container, fresh)) {
    syncChildren(container, fresh);
    return;
  }
  const focused = document.activeElement;
  const path = container.contains(focused)
    ? nodePath(container, focused)
    : null;
  container.replaceChildren(...fresh.childNodes);
  const twin = path && nodeAt(container, path);
  if (twin && twin.tagName === focused.tagName && twin.type === focused.type) {
    if ("value" in focused && focused.type !== "button") {
      twin.value = focused.value;
    }
    twin.focus();
  }
}

function sameShape(a, b) {
  if (a.nodeType !== b.nodeType) return false;
  if (a.nodeType !== Node.ELEMENT_NODE) return true;
  if (
    a.tagName !== b.tagName ||
    a.getAttribute("type") !== b.getAttribute("type")
  )
    return false;
  if (a.childNodes.length !== b.childNodes.length) return false;
  for (let i = 0; i < a.childNodes.length; i++)
    if (!sameShape(a.childNodes[i], b.childNodes[i])) return false;
  return true;
}

function syncChildren(a, b) {
  a.childNodes.forEach((child, i) => syncNode(child, b.childNodes[i]));
}

function syncNode(a, b) {
  if (a.nodeType !== Node.ELEMENT_NODE) {
    if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
    return;
  }
  for (const { name } of [...a.attributes])
    if (!b.hasAttribute(name)) a.removeAttribute(name);
  for (const { name, value } of [...b.attributes])
    if (a.getAttribute(name) !== value) a.setAttribute(name, value);
  syncChildren(a, b);
  if (a === document.activeElement) return;
  if (a.matches("input, select, textarea")) {
    if (a.value !== b.value) a.value = b.value;
    if (a.checked !== b.checked) a.checked = b.checked;
  }
}

function nodePath(root, node) {
  const path = [];
  for (let n = node; n !== root; n = n.parentNode)
    path.unshift([...n.parentNode.childNodes].indexOf(n));
  return path;
}

function nodeAt(root, path) {
  return path.reduce((n, i) => n?.childNodes[i], root);
}

function renderEdgeProps(body, sel) {
  body.append(idRow(sel.src + " →|" + sel.line + "| " + sel.tgt));
  body.append(
    actionControl("Add station on this edge", () =>
      splitEdge(sel.src, sel.tgt, sel.line),
    ),
  );
  body.append(
    deleteControl("Delete edge", () => {
      const lineNo = findEdgeLineNo(sel.src, sel.tgt, sel.line);
      if (lineNo >= 0) deleteEdge(lineNo);
      clearSelection();
    }),
  );
}

function renderStationProps(body, id) {
  body.append(idRow("id: " + id));
  if (editableStationDecl(id) != null) {
    body.append(
      propRow(
        "Label",
        textControl(stationLabel(id), (v) => renameStation(id, v.trim() || id)),
      ),
    );
  } else {
    const note = document.createElement("div");
    note.className = "prop-empty";
    note.textContent = "Declared inline in an edge; rename it in the text.";
    body.append(note);
  }
  body.append(deleteControl("Delete station", () => deleteStation(id)));
}

function renderSectionProps(body, id) {
  const block = findSectionBlock(id);
  body.append(idRow("id: " + id));
  if (block) {
    body.append(
      propRow(
        "Name",
        textControl((block.name || "").trim(), (v) =>
          renameSection(id, v.trim() || id),
        ),
      ),
    );
    const grid = currentGrid(id);
    const wrap = document.createElement("div");
    wrap.className = "prop-grid";
    const colInput = numControl(grid ? grid.col : "");
    const rowInput = numControl(grid ? grid.row : "");
    const commit = () => {
      const c = colInput.value.trim();
      const r = rowInput.value.trim();
      const now = currentGrid(id);
      if (c === "" && r === "") setSectionGrid(id, null);
      else
        setSectionGrid(
          id,
          c === "" ? 0 : c,
          r === "" ? 0 : r,
          now ? now.rowspan : 1,
          now ? now.colspan : 1,
        );
    };
    colInput.addEventListener("change", commit);
    rowInput.addEventListener("change", commit);
    wrap.append(colInput, rowInput);
    body.append(propRow("Grid col, row (blank = auto)", wrap));
    body.append(propRow("Direction", directionControl(id)));
    if (grid)
      body.append(
        actionControl("Back to auto placement", () => setSectionGrid(id, null)),
      );
  }
  body.append(deleteControl("Delete section", () => deleteSection(id)));
}

function renderLineProps(body, id) {
  const defs = parseLineDefs();
  const def = defs.find((d) => d.id === id);
  body.append(idRow("line: " + id));
  if (def) {
    body.append(
      propRow(
        "Display name",
        textControl(def.name, (v) => renameLine(id, v.trim() || id)),
      ),
    );
    const color = document.createElement("input");
    color.type = "color";
    color.value = swatchColor(def);
    wireLineColorInput(color, def.id);
    const reset = document.createElement("button");
    reset.type = "button";
    reset.textContent = "Use theme colour";
    reset.hidden = !def.pinned;
    reset.addEventListener("click", () => setLineColor(def.id, null));
    const colorRow = document.createElement("div");
    colorRow.append(color, reset);
    body.append(propRow("Colour", colorRow));
    body.append(
      propRow(
        "Line order (bundles stack lines in this order)",
        lineOrderControl(id),
      ),
    );
  }
  const heading = document.createElement("label");
  heading.className = "prop-row";
  heading.textContent = "Edges on this line";
  body.append(heading);
  const list = document.createElement("div");
  list.className = "prop-edges";
  const edges = parseEdges().filter((e) => e.lines.includes(id));
  if (!edges.length) {
    const empty = document.createElement("div");
    empty.className = "prop-empty";
    empty.textContent = "No edges on this line.";
    list.append(empty);
  }
  edges.forEach((e) => list.append(edgeRow(e, id, defs)));
  body.append(list);
}

function edgeRow(edge, lineId, defs) {
  const row = document.createElement("div");
  row.className = "prop-edge";
  row.dataset.src = edge.src;
  row.dataset.tgt = edge.tgt;
  const lineNo = () => findEdgeLineNo(row.dataset.src, row.dataset.tgt, lineId);
  const ends = document.createElement("span");
  ends.className = "ends";
  ends.textContent = edge.src + " → " + edge.tgt;
  ends.title = ends.textContent;
  row.append(ends);
  if (edge.lines.length === 1) {
    const select = document.createElement("select");
    defs.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.id;
      opt.textContent = d.id;
      if (d.id === lineId) opt.selected = true;
      select.append(opt);
    });
    select.addEventListener("change", () => {
      const n = lineNo();
      if (n >= 0) reassignEdgeLine(n, select.value);
    });
    row.append(select);
  }
  const add = document.createElement("button");
  add.className = "add";
  add.textContent = "+";
  add.title = "Add a station on this edge";
  add.addEventListener("click", () =>
    splitEdge(row.dataset.src, row.dataset.tgt, lineId),
  );
  row.append(add);
  const del = document.createElement("button");
  del.className = "del";
  del.textContent = "×";
  del.title = "Delete edge";
  del.addEventListener("click", () => {
    const n = lineNo();
    if (n >= 0) deleteEdge(n);
  });
  row.append(del);
  return row;
}

function numControl(value) {
  const input = document.createElement("input");
  input.type = "number";
  input.min = "0";
  input.step = "1";
  input.value = value;
  return input;
}

function currentGrid(id) {
  const m = editor
    .getValue()
    .match(
      new RegExp(
        "^\\s*%%metro\\s+grid:\\s*" +
          escapeRe(id) +
          "\\s*\\|\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*(\\d+))?(?:\\s*,\\s*(\\d+))?",
        "m",
      ),
    );
  return m
    ? { col: m[1], row: m[2], rowspan: m[3] || 1, colspan: m[4] || 1 }
    : null;
}

const renameLine = asOneEdit(function renameLine(lineId, text) {
  const def = lineDef(lineId);
  // A pipe would split the declaration's fields.
  const name = text.replaceAll("|", " ").trim();
  if (!def || !name) return;
  replaceLine(
    def.line,
    editor
      .getLine(def.line)
      .replace(
        /^(\s*%%metro\s+line:\s*[^|]+\|\s*)([^|]+?)(\s*(?:\||$))/,
        (_, head, _name, tail) => head + name + tail,
      ),
  );
  doRender();
});

function wireEditTools() {
  document
    .querySelectorAll(".mode-btn")
    .forEach((b) =>
      b.addEventListener("click", () =>
        setMode(
          b.dataset.mode === editMode && editMode !== "select"
            ? "select"
            : b.dataset.mode,
        ),
      ),
    );
  el("btn-add-section").addEventListener("click", () => {
    setMode("select");
    addSection();
  });
  el("preview").addEventListener("click", onPreviewClick);
  el("preview").addEventListener("dblclick", onPreviewDblClick);
  wireFreeEdit();
  wireCanvasText();
  el("prop-close").addEventListener("click", () => {
    const selected =
      editMode === "free-edit" ? freeSelected.length > 0 : Boolean(selection);
    if (selectedText) selectText(null);
    else if (!selected) setMapSettingsOpen(false);
    else if (editMode === "free-edit") setFreeSelection([]);
    else clearSelection();
  });
  // A click outside the picker that is also outside the canvas dismisses it; a
  // click inside the canvas is the connect flow itself, so it is left alone.
  document.addEventListener("click", (e) => {
    const picker = el("line-picker");
    if (!linePickerOpen()) return;
    if (!picker.contains(e.target) && !e.target.closest("#preview"))
      closeLinePicker();
  });
}

function textSourceAt(x, y) {
  for (const hit of document.elementsFromPoint(x, y)) {
    const text = hit.closest("text");
    if (!text) continue;
    const source = (value, commit, multiline = false) => ({
      text,
      value,
      commit,
      multiline,
    });
    const station = text.getAttribute("data-station-id");
    if (station) {
      if (editableStationDecl(station) == null) continue;
      return source(
        stationLabel(station),
        (v) => renameStation(station, v),
        true,
      );
    }
    const section = text.getAttribute("data-section-id");
    const block = section && findSectionBlock(section);
    if (block) return source(block.name, (v) => renameSection(section, v));
    const line =
      text.getAttribute("data-line-id") &&
      lineDef(text.getAttribute("data-line-id"));
    if (line) return source(line.name, (v) => renameLine(line.id, v));
    if (text.classList.contains("nf-metro-title"))
      return source(mapTitle(), renameTitle);
  }
  return null;
}

// Grows a textarea to its content, whatever its box-sizing.
function fitTextArea(input) {
  input.style.height = "auto";
  const css = getComputedStyle(input);
  const extra =
    css.boxSizing === "border-box"
      ? input.offsetHeight - input.clientHeight
      : -(parseFloat(css.paddingTop) + parseFloat(css.paddingBottom));
  input.style.height = `${input.scrollHeight + extra}px`;
}

// A textarea laid over drawn text. `onInput(value)` sees each edit and
// `onClose(save, value)` runs once when it closes: Escape closes with save
// false, any other way out (blur, a click elsewhere, the commit key) with true.
// Free edit's canvas cancels pointerdown, so focus never leaves the input and
// blur alone would not fire on a click elsewhere.
function openTextEditor({
  className,
  host,
  value,
  style,
  commitsOn,
  onInput,
  onClose,
}) {
  const input = document.createElement("textarea");
  input.className = className;
  input.rows = 1;
  input.value = value;
  Object.assign(input.style, style);
  host.append(input);
  let closed = false;
  const close = (save) => {
    if (closed) return;
    closed = true;
    document.removeEventListener("pointerdown", outside, true);
    input.remove();
    onClose(save, input.value);
  };
  const outside = (ev) => ev.target !== input && close(true);
  document.addEventListener("pointerdown", outside, true);
  input.addEventListener("input", () => {
    fitTextArea(input);
    onInput?.(input.value);
  });
  input.addEventListener("keydown", (k) => {
    if (k.isComposing) return;
    if (commitsOn(k)) {
      k.preventDefault();
      close(true);
    } else if (k.key === "Escape") {
      k.preventDefault();
      k.stopPropagation();
      close(false);
    }
  });
  input.addEventListener("blur", () => close(true));
  fitTextArea(input);
  input.focus();
  input.select();
  return { input, close };
}

function onPreviewDblClick(e) {
  if (editMode !== "select" && editMode !== "free-edit") return;
  const found = textSourceAt(e.clientX, e.clientY);
  if (!found) return;
  e.preventDefault();
  window.getSelection()?.removeAllRanges();
  const { text, value, commit, multiline } = found;
  const box = text.getBoundingClientRect();
  const fontSize =
    parseFloat(text.getAttribute("font-size") || 13) *
    (text.getScreenCTM()?.a || 1);
  const font = getComputedStyle(text);
  const scale = Math.max(fontSize, 12) / fontSize;
  // Only station labels take line breaks, spelled as a literal `\n` in the
  // source; every other text is one line.
  openTextEditor({
    className: "inline-text-edit",
    host: el("preview").closest(".nfm-playground"),
    value: multiline ? value.replaceAll("\\n", "\n") : value,
    style: {
      left: `${box.left}px`,
      top: `${box.top}px`,
      width: `${Math.max(box.width * scale + 24, 120)}px`,
      fontSize: `${Math.max(fontSize, 12)}px`,
      fontFamily: font.fontFamily,
      fontWeight: font.fontWeight,
    },
    commitsOn: (k) => k.key === "Enter" && (!k.shiftKey || !multiline),
    onClose: (save, typed) => {
      const next = typed.trim().replaceAll("\n", multiline ? "\\n" : " ");
      if (!save || !next || next === value) return;
      const before = editor.getValue();
      commit(next);
      recordSourceChange(before);
    },
  });
}

// Escape steps back one level: the line picker, then the selection, then the
// mode.
function editEscape() {
  if (placingText) {
    setPlacingText(false);
  } else if (selectedText) {
    selectText(null);
  } else if (linePickerOpen()) {
    closeLinePicker();
    pendingSource = null;
    highlightSelection();
  } else if (editMode === "free-edit" && freeSelected.length) {
    setFreeSelection([]);
  } else if (editMode !== "select") {
    setMode("select");
  } else if (selection) {
    clearSelection();
  } else if (fullWindow()) {
    setFullWindow(false);
  }
}

/* ---------------------------- full window ---------------------------- */

// Full window covers the site's header and sidebar and is kept in the URL
// (`?full=1`), so a reload or a shared link opens the same way. Browser full
// screen needs a click, so it is a separate button shown only in full window.
function fullWindow() {
  return document.documentElement.classList.contains("nfm-full");
}

function setFullWindow(on) {
  document.documentElement.classList.toggle("nfm-full", on);
  el("btn-full-window").setAttribute("aria-pressed", String(on));
  el("btn-screen").classList.toggle(
    "hidden",
    !on || !document.fullscreenEnabled,
  );
  const url = new URL(location.href);
  if (on) url.searchParams.set("full", "1");
  else url.searchParams.delete("full");
  history.replaceState(history.state, "", url);
  if (!on && document.fullscreenElement) document.exitFullscreen();
  requestAnimationFrame(() => editor.refresh());
}

function toggleScreen() {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch(() => {});
}

function wireFullWindow() {
  el("btn-full-window").addEventListener("click", () =>
    setFullWindow(!fullWindow()),
  );
  el("btn-screen").addEventListener("click", toggleScreen);
  document.addEventListener("fullscreenchange", () =>
    el("btn-screen").setAttribute(
      "aria-pressed",
      String(Boolean(document.fullscreenElement)),
    ),
  );
  const full = new URLSearchParams(location.search).get("full");
  if (full !== null && full !== "0" && full !== "false") setFullWindow(true);
}

// `?mode=<mode>` (for example `?mode=free-edit`) opens in that edit mode.
function applyModeParam() {
  const mode = new URLSearchParams(location.search).get("mode");
  if (
    mode &&
    document.querySelector(`.mode-btn[data-mode="${CSS.escape(mode)}"]`)
  )
    setMode(mode);
}

/* ------------------------------ free edit ------------------------------ */

// Free edit moves the rendered geometry by hand without touching the source.
// The state is a canonical changeset (one entry per changed target, engine
// value -> user value) that Python owns: each drag is sent as gestures, the
// worker folds them into the changeset, and the result's `edits` replace ours.
// Undo/redo snapshots live only in memory; everything persisted or shared is
// the canonical changeset alone.
const EDITS_FORMAT = "nf-metro-edits";
const EDITS_VERSION = 1;
const SVG_NS = "http://www.w3.org/2000/svg";
const DRAG_THRESHOLD_PX = 4;
const UNDO_LIMIT = 200;
// Screen distance within which a dragged section edge locks onto another's.
const ALIGN_SNAP_PX = 6;
const AXIS_EPS = 0.01;

// Each selectable kind: the edit op that moves it and its geometry table.
const KINDS = {
  section: { op: "move_section", table: "sections" },
  station: { op: "move_station", table: "stations" },
  port: { op: "move_port", table: "ports" },
  junction: { op: "move_junction", table: "junctions" },
  legend: { op: "move_legend", table: "legends" },
  logo: { op: "move_logo", table: "logos" },
  route: { op: "route_shape", table: "routes" },
};
const NODE_KINDS = ["station", "port", "junction"];
const HANDLE_KINDS = {
  "section-move": "section",
  "section-resize": "section",
  station: "station",
  port: "port",
  junction: "junction",
  legend: "legend",
  "legend-resize": "legend",
  logo: "logo",
  "logo-resize": "logo",
  segment: "route",
  vertex: "route",
};
const OCTILINEAR = [
  [1, 0],
  [1, 1],
  [0, 1],
  [-1, 1],
  [-1, 0],
  [-1, -1],
  [0, -1],
  [1, -1],
];

let freeEdits = [];
let pendingGestures = [];
let gestureRenderId = 0;
let gesturesInFlight = 0;
// The changeset as the user last left it, in the layout they edited it on.
// A render with no new gesture carries it from that layout onto the current
// one, so trying another theme and coming back restores it exactly, which
// carrying the already-carried edits would not.
let editsAnchor = null;
let editUndo = [];
let editRedo = [];
let lastGeometry = null;
let lastBaseline = null;
let lastPlanKey = null;
let lastEditReport = { skipped: [], drifted: [], warnings: [] };
// Why the last gesture was refused, shown until the next one.
let lastGestureErrors = [];
let freeSelected = []; // [{ kind: keyof KINDS, id }], most recent last
let dragState = null;
let suppressNextClick = false;
const gestureWaiters = [];

function editTarget(edit) {
  return (
    edit.section ||
    edit.station ||
    edit.port ||
    edit.junction ||
    edit.legend ||
    edit.logo ||
    edit.bundle ||
    edit.route
  );
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function releaseGestureWaiters() {
  gestureWaiters.splice(0).forEach((resolve) => resolve(freeEdits));
}

function sendGesture(gesture) {
  const gestures = Array.isArray(gesture) ? gesture : [gesture];
  if (!gestures.length) return Promise.resolve(freeEdits);
  dropMapHash();
  if (engineView) setEngineView(false);
  pendingGestures.push(...gestures);
  host.gesture();
  doRender();
  return gesturesDrawn();
}

// Resolves once no gesture is waiting on its render, drawn or dropped.
function gesturesDrawn() {
  if (!pendingGestures.length) return Promise.resolve(freeEdits);
  return new Promise((resolve) => gestureWaiters.push(resolve));
}

// The newest value a target is headed for: a gesture still waiting on its
// render wins over the last drawn geometry, so quick repeated nudges add up.
function latestAfter(op, target, drawn) {
  for (let i = pendingGestures.length - 1; i >= 0; i--) {
    const g = pendingGestures[i];
    if (g.op === op && editTarget(g) === target) return g.after;
  }
  return drawn;
}

function nodePosition(kind, id) {
  const node = geometryEntry(kind, id);
  return node && latestAfter(KINDS[kind].op, id, [node.x, node.y]);
}

// Where a section's move has taken it, which is not its drawn box: a resize
// can shift the box's corner without moving the content. A move gesture is
// measured from here.
function sectionMoveOrigin(id, pending = true) {
  const committed = freeEdits.find(
    (e) => e.op === "move_section" && e.section === id,
  );
  const base = lastBaseline && lastBaseline.sections[id];
  let origin = null;
  if (committed) origin = committed.after;
  else if (base) origin = [base.bbox.x, base.bbox.y];
  return pending ? latestAfter("move_section", id, origin) : origin;
}

// A section's box as it will be drawn once pending gestures land.
function sectionBox(id) {
  const sec = lastGeometry && lastGeometry.sections[id];
  if (!sec) return null;
  const pendingBox = latestAfter("section_bbox", id, null);
  if (pendingBox) return pendingBox;
  const now = sectionMoveOrigin(id);
  const drawn = sectionMoveOrigin(id, false);
  const shift = now && drawn ? sub(now, drawn) : [0, 0];
  return { ...sec.bbox, x: sec.bbox.x + shift[0], y: sec.bbox.y + shift[1] };
}

function pushCapped(stack, entry) {
  stack.push(entry);
  if (stack.length > UNDO_LIMIT) stack.shift();
}

// Undo entries are `{ edits }` (a changeset snapshot), `{ text }` (one
// text-box line change) or `{ source }` (a whole-source change made on the
// map, which free edit's stacks would otherwise not see).
function pushUndo(stack, edits) {
  const snapshot = JSON.stringify(edits);
  if (stack.at(-1)?.edits !== snapshot) pushCapped(stack, { edits: snapshot });
}

function setFreeEdits(edits, { record = true } = {}) {
  dropMapHash();
  if (record) host.edited();
  if (engineView) setEngineView(false);
  if (record) {
    pushUndo(editUndo, freeEdits);
    editRedo = [];
  }
  freeEdits = edits;
  editsAnchor = edits;
  scheduleDraftSave();
  doRender();
}

// Moves one entry from `from` to `to`: a snapshot restores the changeset, a
// text or source entry replays its edit (`side` is "before" or "after").
function stepFreeEdit(from, to, side) {
  if (pendingGestures.length || !from.length) return false;
  const entry = from.pop();
  if (entry.text || entry.source) {
    to.push(entry);
    if (entry.text) replayTextChange(entry.text, side);
    else replaySourceChange(entry.source, side);
    return true;
  }
  pushUndo(to, freeEdits);
  setFreeEdits(JSON.parse(entry.edits), { record: false });
  return true;
}

function recordSourceChange(before) {
  const after = editor.getValue();
  if (editMode !== "free-edit" || after === before) return;
  pushCapped(editUndo, { source: { before, after } });
  editRedo = [];
  updateFreeEditStatus();
}

function replaySourceChange(change, side) {
  // Skipped unless the source is still what the entry recorded.
  const expected = change[side === "before" ? "after" : "before"];
  if (editor.getValue() === expected) {
    // Replace only the span that differs, so the cursor and scroll position
    // outside it are left alone.
    const from = editor.getValue();
    const to = change[side];
    let head = 0;
    while (head < from.length && head < to.length && from[head] === to[head])
      head++;
    let tail = 0;
    while (
      tail < from.length - head &&
      tail < to.length - head &&
      from[from.length - 1 - tail] === to[to.length - 1 - tail]
    )
      tail++;
    editor.replaceRange(
      to.slice(head, to.length - tail),
      editor.posFromIndex(head),
      editor.posFromIndex(from.length - tail),
      foldingOrigin("source-replay"),
    );
  } else toast("The source changed since, so this step was skipped.");
  doRender();
  updateFreeEditStatus();
}

const undoFreeEdit = () => stepFreeEdit(editUndo, editRedo, "before");
const redoFreeEdit = () => stepFreeEdit(editRedo, editUndo, "after");

// Undo follows the mode: hand edits in free edit, the source everywhere else.
function undoAny() {
  if (EMBED) return host.undo();
  if (editMode === "free-edit") undoFreeEdit();
  else editor.undo();
}

function redoAny() {
  if (EMBED) return host.redo();
  if (editMode === "free-edit") redoFreeEdit();
  else editor.redo();
}

// The source as it was before the playground's own controls (a section's
// direction, grid cell, ...) first changed it, or null when they have not
// since the map was opened or last typed in. Programmatic changes carry no
// origin; typing, pasting and loading do.
let sourceBeforeTweaks = null;
const TYPED_ORIGIN = /^(\+input|\+delete|paste|cut|drag|\*compose)/;

function noteSourceOrigin(origin) {
  if (!origin) {
    if (sourceBeforeTweaks === null) sourceBeforeTweaks = editor.getValue();
  } else if (origin === "setValue" || TYPED_ORIGIN.test(origin)) {
    sourceBeforeTweaks = null;
  }
}

// A render of this source records its layout without reading a direction
// change in it as a section turned by hand.
let untwistedSource = null;

function hasTweaks() {
  return (
    freeEdits.length > 0 ||
    (sourceBeforeTweaks !== null && sourceBeforeTweaks !== editor.getValue())
  );
}

// Back to the map as it was before any hand edit or control change.
function resetFreeEdits() {
  if (!hasTweaks()) return;
  const source = sourceBeforeTweaks;
  if (source !== null && source !== editor.getValue()) {
    untwistedSource = source;
    const last = editor.lastLine();
    editor.replaceRange(
      source,
      { line: 0, ch: 0 },
      { line: last, ch: editor.getLine(last).length },
      "reset",
    );
  }
  sourceBeforeTweaks = null;
  setFreeEdits([]);
  toast("Hand edits and layout changes cleared");
}

// A saved map carries its hand edits as a last `%%metro edits:` line
// (nf_metro.edits.embed). The editor's text never holds it; `freeEdits` does,
// and a read-only widget under the last line shows the line a save would write.
const embeddedEditsLine = () => /^[ \t]*%%metro[ \t]+edits:[^\n]*(?:\n|$)/gm;

function splitEmbeddedEdits(source) {
  const lines = source.match(embeddedEditsLine());
  if (!lines) return { source, payload: null };
  const last = lines[lines.length - 1];
  return {
    source: source.replace(embeddedEditsLine(), "").trimEnd() + "\n",
    payload: last.slice(last.indexOf(":") + 1).trim(),
    line: last.replace(/\n$/, ""),
  };
}

async function encodeEmbeddedEdits(edits, { raw = false } = {}) {
  const data = { nf_metro_version: nfMetroVersion, edits };
  if (raw) return JSON.stringify({ version: EDITS_VERSION, ...data });
  return `v${EDITS_VERSION}.${await b64urlEncodeGz(JSON.stringify(data))}`;
}

async function decodeEmbeddedEdits(payload) {
  let data;
  if (payload.startsWith("{")) {
    data = JSON.parse(payload);
    if (data?.version !== EDITS_VERSION)
      throw new Error("unsupported edits version");
  } else {
    const dot = payload.indexOf(".");
    if (payload.slice(0, dot) !== `v${EDITS_VERSION}`)
      throw new Error("unsupported edits version");
    data = JSON.parse(await b64urlDecodeGz(payload.slice(dot + 1)));
  }
  if (!data || !Array.isArray(data.edits)) throw new Error("not a changeset");
  return data.edits;
}

// What a saved map or link carries: the hand edits the drawing needs, without
// those the rest already draw. The session keeps every edit for undo.
// freeEdits is replaced, never changed in place, so its identity keys the
// compacted copy.
let compacted = { edits: null, kept: null };
async function savedEdits() {
  if (!freeEdits.length || !workerReady) return freeEdits;
  if (compacted.edits === freeEdits) return compacted.kept;
  const edits = freeEdits;
  try {
    const kept = await workerCall("compact", { edits: JSON.stringify(edits) });
    compacted = { edits, kept };
    return kept;
  } catch (_) {
    return edits;
  }
}

async function sourceWithEdits(source, options) {
  const body = splitEmbeddedEdits(source).source;
  const edits = await savedEdits();
  if (!edits.length) return body;
  const line = `%%metro edits: ${await encodeEmbeddedEdits(edits, options)}`;
  return `${body.trimEnd()}\n\n${line}\n`;
}

let editsLineWidget = null;
let editsLineKey = "[]";
let editsLineText = "";

function refreshEditsLine() {
  const key = JSON.stringify(freeEdits);
  if (key === editsLineKey) {
    placeEditsLine();
    return;
  }
  editsLineKey = key;
  if (!freeEdits.length) {
    editsLineText = "";
    placeEditsLine();
    return;
  }
  encodeEmbeddedEdits(freeEdits).then((payload) => {
    if (key !== editsLineKey) return;
    editsLineText = `%%metro edits: ${payload}`;
    placeEditsLine();
  });
}

function placeEditsLine() {
  const last = editor.lastLine();
  const shown = editsLineWidget?.node.textContent;
  if (
    editsLineWidget &&
    shown === editsLineText &&
    editor.getLineNumber(editsLineWidget.line) === last
  )
    return;
  editsLineWidget?.clear();
  editsLineWidget = null;
  if (!editsLineText) return;
  const node = document.createElement("div");
  node.className = "nfm-edits-line";
  node.id = "edits-line";
  node.title = "Hand edits, written as the map's last line when it is saved";
  node.textContent = editsLineText;
  editsLineWidget = editor.addLineWidget(last, node);
}

// Text entering the editor with an edits line (an opened file, a paste)
// lands without it, and its changeset replaces the current hand edits.
function takeEmbeddedEdits(change) {
  const { source, payload, line } = splitEmbeddedEdits(change.text.join("\n"));
  if (payload === null) return;
  change.update(undefined, undefined, source.replace(/\n$/, "").split("\n"));
  const generation = documentGeneration;
  decodeEmbeddedEdits(payload).then(
    (edits) => {
      if (generation === documentGeneration)
        setFreeEdits(edits, { record: false });
    },
    () => {
      if (generation === documentGeneration) host.unreadableEdits(line);
      toast("This map's hand edits couldn't be read");
    },
  );
}

// Edits target one map; a different document starts with none.
let documentGeneration = 0;
function discardFreeEdits() {
  cancelInteractions();
  documentGeneration += 1;
  freeEdits = [];
  editsAnchor = null;
  pendingGestures = [];
  releaseGestureWaiters();
  editUndo = [];
  editRedo = [];
  freeSelected = [];
  settledLayout = null;
  lastPlanKey = null;
}

// Drops what is half done on the document being replaced, so that none of it
// reaches the next one. It runs while the editor holds the replaced source:
// typing that commits as it loses focus lands there. A station or section
// stays selected, for the next document to keep or drop.
function cancelInteractions() {
  const field = document.activeElement;
  const editing = "#prop-panel, #drop-target, .inline-text-edit";
  if (isTypingTarget(field) && field.closest(editing)) field.blur();
  cancelDrag();
  // A picker's `change` need not come, so a write it has waiting is dropped.
  for (const cancel of waitingThrottles) cancel();
  closeLinePicker();
  document
    .querySelectorAll("dialog.modal-dialog[open]")
    .forEach((dialog) => dialog.close());
  inlineTextPending = null;
  // A line list's rows remember which of them is being dragged.
  el("line-order-list").replaceChildren();
  // Text box ids repeat from map to map, and a selected one takes keys.
  selectedText = null;
  pendingSource = null;
}

// A different document, arriving with hand edits of its own.
function adoptFreeEdits(edits) {
  discardFreeEdits();
  freeEdits = edits;
  editsAnchor = edits;
}

// The documentGeneration the render in flight was asked for.
let renderGeneration = 0;

function noteRenderGestures(id) {
  gestureRenderId = id;
  gesturesInFlight = pendingGestures.length;
  renderGeneration = documentGeneration;
}

function renderReplaced() {
  return renderGeneration !== documentGeneration;
}

function onFreeEditRender(id, res) {
  const sent = id === gestureRenderId ? gesturesInFlight : 0;
  if (res.ok) {
    const edits = res.edits || [];
    if (sent && JSON.stringify(edits) !== JSON.stringify(freeEdits)) {
      pushUndo(editUndo, freeEdits);
      editRedo = [];
      host.edited();
    }
    freeEdits = edits;
    if (sent) editsAnchor = edits;
    lastGeometry = res.geometry || null;
    if (res.baseline) {
      lastBaseline = res.baseline;
      lastPlanKey = res.plan_key;
    }
    lastEditReport = {
      skipped: res.skipped || [],
      drifted: res.drifted || [],
      warnings: res.rule_warnings || [],
    };
    if (lastGeometry && !renderQueued) {
      const now = layoutSnapshot(lastGeometry, lastEditReport, inFlightSource);
      const untwisted = untwistedSource !== null;
      if (requestedSource === untwistedSource) untwistedSource = null;
      const turn = untwisted
        ? { stale: [], gestures: [] }
        : turnedLayout(settledLayout, now);
      settledLayout = now;
      if (turn.stale.length) {
        const stale = new Set(turn.stale);
        setFreeEdits(freeEdits.filter((e) => !stale.has(e)));
      }
      if (turn.gestures.length) {
        sendGesture(turn.gestures);
        toast(
          `${turn.gestures.map((g) => g.section).join(", ")} laid out as before, turned`,
        );
      } else if (turn.stale.length) {
        toast(
          `${plural(turn.stale.length, "hand edit")} on the old layout removed`,
        );
      }
    }
    if (sent) lastGestureErrors = res.gesture_errors || [];
    lastGestureErrors.forEach((msg) => toast(msg));
    if (sent || lastEditReport.drifted.length) scheduleDraftSave();
  } else if (sent) {
    toast("That edit could not be drawn; it was dropped.");
  }
  pendingGestures.splice(0, sent);
  if (!pendingGestures.length) releaseGestureWaiters();
  freeSelected = freeSelected.filter((s) => geometryEntry(s.kind, s.id));
  updateFreeEditStatus();
  drawOverlay();
  if (editMode === "free-edit") renderPropPanel();
  onTextRender();
}

function geometryEntry(kind, id, geometry = lastGeometry) {
  const table = geometry && geometry[KINDS[kind].table];
  return table ? table[id] : undefined;
}

function updateFreeEditStatus() {
  const n = freeEdits.length;
  el("free-edit-count").textContent = plural(n, "hand edit");
  el("btn-free-undo").disabled = !editUndo.length;
  el("btn-free-redo").disabled = !editRedo.length;
  el("btn-free-reset").disabled = !hasTweaks();
  el("btn-edits-download").disabled = !n;
  el("btn-save-mmd-raw").disabled = !n;
  el("btn-save-mmd").textContent = n ? "Map + edits" : "Map";
  const parts = [];
  if (n && editMode !== "free-edit")
    parts.push(`${plural(n, "hand edit")} applied.`);
  const skipped = lastEditReport.skipped;
  if (skipped.length)
    parts.push(
      `${plural(skipped.length, "edit")} no longer ${skipped.length === 1 ? "applies" : "apply"} to this map: ` +
        skipped.map((s) => s.reason).join("; ") +
        ".",
    );
  if (lastGestureErrors.length)
    parts.push(`Not applied: ${lastGestureErrors.join("; ")}.`);
  const warnings = lastEditReport.warnings || [];
  if (warnings.length) parts.push(`Check: ${warnings.join("; ")}.`);
  const status = el("free-edit-status");
  status.textContent = parts.join(" ");
  status.classList.toggle("hidden", !parts.length);
}

/* ------------------------------ geometry ------------------------------ */

// Moves snap to half the map's station pitch; holding Alt lifts the grid but
// never the angle rules.
function snapUnit(axis) {
  const pitch = (lastGeometry && lastGeometry.pitch) || { x: 60, y: 40 };
  return pitch[axis] / 2;
}

function snapDelta(d, axis, free) {
  if (free) return round2(d);
  const unit = snapUnit(axis);
  return round2(Math.round(d / unit) * unit);
}

function round2(v) {
  return Math.round(v * 100) / 100;
}

function cross(a, b) {
  return a[0] * b[1] - a[1] * b[0];
}

function sub(a, b) {
  return [a[0] - b[0], a[1] - b[1]];
}

function add(a, b) {
  return [a[0] + b[0], a[1] + b[1]];
}

// Where the line through p along u meets the line through q along v.
function intersect(p, u, q, v) {
  const denom = cross(u, v);
  if (Math.abs(denom) < 1e-9) return null;
  const t = cross(sub(q, p), v) / denom;
  return [p[0] + t * u[0], p[1] + t * u[1]];
}

function sameDirection(a, b) {
  return a[0] * b[0] + a[1] * b[1] > 0;
}

function segmentAxis(a, b) {
  if (Math.abs(a[1] - b[1]) < AXIS_EPS) return "h";
  if (Math.abs(a[0] - b[0]) < AXIS_EPS) return "v";
  return null;
}

// A transition between two runs along one axis slides along that axis, so
// dragging an S-curve's diagonal moves where the S happens, not its shape.
function transitionAxis(pts, index) {
  const before = index > 0 ? segmentAxis(pts[index - 1], pts[index]) : null;
  const after =
    index + 2 < pts.length ? segmentAxis(pts[index + 1], pts[index + 2]) : null;
  const axes = new Set([before, after].filter(Boolean));
  return axes.size === 1 ? [...axes][0] : null;
}

// Room a turn needs on each side; the renderer's rules publish it.
function turnRoom() {
  return (lastGeometry && lastGeometry.turn_room) || 12;
}

// Limit a transition's slide along `axis` so it keeps a turn's room from the
// corners before and after it, like a slider stopping at its ends.
function clampSlide(pts, index, axis, d) {
  const a = pts[index][axis];
  const b = pts[index + 1][axis];
  let lo = -Infinity;
  let hi = Infinity;
  const limit = (from, to) => {
    // `from` may not come within a turn's room of `to` or cross it.
    if (to < from) lo = Math.max(lo, to + turnRoom() - from);
    else hi = Math.min(hi, to - turnRoom() - from);
  };
  if (index > 0) limit(a, pts[index - 1][axis]);
  if (index + 2 < pts.length) limit(b, pts[index + 2][axis]);
  return round2(Math.min(hi, Math.max(lo, d)));
}

// A transition slid next to a route's start (or end) locks onto the
// transitions of the other routes leaving (or joining) the same node, so a
// fan can be made symmetric by hand.
function alignToFan(rid, index, off, free) {
  const geo = lastGeometry;
  const pts = geo.routes[rid].points;
  const axis = transitionAxis(pts, index);
  if (free || !axis) return { off, guides: [] };
  const k = axis === "h" ? 0 : 1;
  const atStart = index === 1;
  const atEnd = index === pts.length - 3;
  if (!atStart && !atEnd) return { off, guides: [] };
  const vertex = atStart ? pts[1] : pts[pts.length - 2];
  const node = atStart ? geo.routes[rid].source : geo.routes[rid].target;
  const tol = ALIGN_SNAP_PX / Math.max(currentScale(), 0.05);
  let best = null;
  Object.entries(geo.routes).forEach(([other, route]) => {
    if (other === rid) return;
    if ((atStart ? route.source : route.target) !== node) return;
    const q = route.points;
    if (q.length < 4) return;
    const j = atStart ? 1 : q.length - 3;
    if (transitionAxis(q, j) !== axis) return;
    const sibling = atStart ? q[1] : q[q.length - 2];
    const d = sibling[k] - (vertex[k] + off[k]);
    if (Math.abs(d) <= tol && (!best || Math.abs(d) < Math.abs(best.d)))
      best = { d, sibling };
  });
  if (!best) return { off, guides: [] };
  const snapped = off.slice();
  snapped[k] = round2(off[k] + best.d);
  const mine = add(vertex, snapped);
  return { off: snapped, guides: [{ span: [mine, best.sibling] }] };
}

// The drag offset along a segment's normal, snapped so the segment moves in
// half-pitch steps (a diagonal by its horizontal crossing point).
function segmentOffset(pts, index, dx, dy, free) {
  const [ax, ay] = pts[index];
  const [bx, by] = pts[index + 1];
  const axis = segmentAxis(pts[index], pts[index + 1]);
  if (axis === "h") return [0, snapDelta(dy, "y", free)];
  if (axis === "v") return [snapDelta(dx, "x", free), 0];
  const slide = transitionAxis(pts, index);
  if (slide === "h")
    return [clampSlide(pts, index, 0, snapDelta(dx, "x", free)), 0];
  if (slide === "v")
    return [0, clampSlide(pts, index, 1, snapDelta(dy, "y", free))];
  const len = Math.hypot(bx - ax, by - ay);
  const n = [-(by - ay) / len, (bx - ax) / len];
  let along = dx * n[0] + dy * n[1];
  if (!free) {
    const step = snapUnit("x") * Math.abs(n[0]);
    along = Math.round(along / step) * step;
  }
  return [n[0] * along, n[1] * along];
}

// A route's first or last straight run dragged along itself moves the bend at
// its inner end, together with that bend on every route meeting the same node
// along the same axis and carrying one of the grabbed bundle's lines, so a
// fan-out or a confluence of those lines slides as one. Cmd/Ctrl keeps it to
// the grabbed bundle.
function endRunSlide(drag, rawDx, rawDy, free) {
  const geo = lastGeometry;
  const route = geo.routes[drag.id];
  const pts = route.points;
  const i = drag.index;
  const last = pts.length - 2;
  const axis = segmentAxis(pts[i], pts[i + 1]);
  if (!axis || pts.length < 4 || (i !== 0 && i !== last)) return null;
  const k = axis === "h" ? 0 : 1;
  const raw = [rawDx, rawDy];
  if (Math.abs(raw[k]) <= Math.abs(raw[1 - k])) return null;
  const atEnd = i === last;
  const node = atEnd ? route.target : route.source;
  const group = routeGroup(drag.id, false);
  const own = new Set(group);
  const lines = new Set(group.map((rid) => geo.routes[rid].line));
  const members = Object.entries(geo.routes)
    .filter(([rid, r]) => {
      const q = r.points;
      if (drag.single ? !own.has(rid) : !lines.has(r.line)) return false;
      if ((atEnd ? r.target : r.source) !== node || q.length < 4) return false;
      return segmentAxis(...(atEnd ? q.slice(-2) : q.slice(0, 2))) === axis;
    })
    .map(([rid, r]) => ({
      rid,
      pts: r.points,
      index: atEnd ? r.points.length - 3 : 1,
    }));
  let d = snapDelta(raw[k], axis === "h" ? "x" : "y", free);
  for (let pass = 0; pass < 2; pass++)
    members.forEach((m) => (d = clampSlide(m.pts, m.index, k, d)));
  const off = k === 0 ? [d, 0] : [0, d];
  return {
    gestures: members.map((m) => ({
      op: "shift_segment",
      route: m.rid,
      index: m.index,
      offset: off,
      single: true,
    })),
    lines: members.map((m) =>
      m.pts.map((q, j) =>
        j === m.index || j === m.index + 1 ? add(q, off) : q,
      ),
    ),
    guides: [],
  };
}

// A corner between a diagonal and a straight run, dragged along the run,
// moves the diagonal without reshaping it: the segment to drag instead, or
// null when the drag is a reshape. At a route's first or last run that is the
// run itself, so the bends meeting at its node slide together.
function cornerSlide(pts, i, rawDx, rawDy) {
  const axes = [
    segmentAxis(pts[i - 1], pts[i]),
    segmentAxis(pts[i], pts[i + 1]),
  ];
  const r = axes.findIndex(Boolean);
  if (r === -1 || axes[1 - r]) return null;
  const run = i - 1 + r;
  const diagonal = i - r;
  const k = axes[r] === "h" ? 0 : 1;
  const raw = [rawDx, rawDy];
  if (Math.abs(raw[k]) <= Math.abs(raw[1 - k])) return null;
  if (run === 0 || run === pts.length - 2) return run;
  return transitionAxis(pts, diagonal) === axes[r] ? diagonal : null;
}

// A route's first or last run that ends at a junction the line runs
// straight through is no end at all: dragged along itself, it slides the
// bend next to it, as a run in the middle of a route would. The segment to
// drag instead, or null.
function runThrough(drag, rawDx, rawDy) {
  const pts = lastGeometry.routes[drag.id].points;
  const i = drag.index;
  const axis = segmentAxis(pts[i], pts[i + 1]);
  if (!axis || pts.length < 3) return null;
  const k = axis === "h" ? 0 : 1;
  const raw = [rawDx, rawDy];
  if (Math.abs(raw[k]) <= Math.abs(raw[1 - k])) return null;
  if (i === 0 && straightThrough(drag.id, false)) return 1;
  if (i === pts.length - 2 && straightThrough(drag.id, true)) return i - 1;
  return null;
}

// The junction a route starts (or ends) at, when one other route runs on
// straight through it: a hidden join that a slide can carry along.
function straightThrough(rid, atEnd) {
  const geo = lastGeometry;
  const route = geo.routes[rid];
  const pts = route.points;
  const node = atEnd ? route.target : route.source;
  if (!geo.junctions?.[node] || pts.length < 2) return null;
  const run = atEnd ? pts.slice(-2) : pts.slice(0, 2);
  const axis = segmentAxis(...run);
  if (!axis) return null;
  const others = Object.entries(geo.routes).filter(
    ([, r]) => (atEnd ? r.source : r.target) === node,
  );
  if (others.length !== 1) return null;
  const q = others[0][1].points;
  const far = atEnd ? q[1] : q[q.length - 2];
  const near = atEnd ? run[0] : run[1];
  if (q.length < 2 || segmentAxis(far, near) !== axis) return null;
  return { node, points: q };
}

// A route's points with any straight-through junction at either end
// replaced by the run beyond it, and `index` renumbered to match, so a
// slide is limited by the corners past a hidden junction, not the junction.
function throughJunctions(rid, index) {
  let pts = lastGeometry.routes[rid].points;
  let at = index;
  const head = straightThrough(rid, false);
  if (head) {
    pts = [...head.points.slice(0, -1), ...pts.slice(1)];
    at += head.points.length - 2;
  }
  const tail = straightThrough(rid, true);
  if (tail) pts = [...pts.slice(0, -1), ...tail.points.slice(1)];
  return { pts, index: at };
}

// The junctions a slide of segment `index` by `off` pushes ahead of it so
// they stay a turn's room from its moved ends, as move gestures.
function pushedJunctions(rids, index, off) {
  const out = { gestures: [], at: {} };
  const k =
    off[0] !== 0 && off[1] === 0 ? 0 : off[1] !== 0 && off[0] === 0 ? 1 : -1;
  if (k === -1) return out;
  rids.forEach((rid) => {
    const route = lastGeometry.routes[rid];
    const pts = route.points;
    [
      [false, 0, index === 1 && pts[index]],
      [true, pts.length - 1, index + 2 === pts.length - 1 && pts[index + 1]],
    ].forEach(([atEnd, j, moved]) => {
      if (!moved || !straightThrough(rid, atEnd)) return;
      const node = atEnd ? route.target : route.source;
      const junction = lastGeometry.junctions[node];
      const now = [junction.x, junction.y];
      const dir = Math.sign(moved[k] - pts[j][k]);
      const reach = moved[k] + off[k] - dir * turnRoom();
      if ((reach - now[k]) * dir >= 0 || out.at[node]) return;
      const after = now.slice();
      after[k] = round2(reach);
      out.at[node] = after;
      out.gestures.push({ op: "move_junction", junction: node, after });
    });
  });
  return out;
}

// A straight run dragged across its own direction prefers the centre of the
// gap between the sections either side of it: within half a snap step of
// that centre, the whole bundle centres on it.
function centreInGap(rids, index, off, raw, free) {
  const out = { off, guides: [] };
  if (free) return out;
  const geo = lastGeometry;
  const runs = rids.map((rid) =>
    geo.routes[rid].points.slice(index, index + 2),
  );
  const run = segmentAxis(...runs[0]);
  if (!run) return out;
  const across = run === "v" ? 0 : 1;
  const along = 1 - across;
  const levels = runs.map((r) => r[0][across]);
  const centre = (Math.min(...levels) + Math.max(...levels)) / 2;
  const lo = Math.min(...runs.flat().map((p) => p[along]));
  const hi = Math.max(...runs.flat().map((p) => p[along]));
  const wanted = centre + raw[across];
  let before = -Infinity;
  let after = Infinity;
  Object.values(geo.sections).forEach((sec) => {
    const b = sec.bbox;
    const start = across === 0 ? b.x : b.y;
    const end = start + (across === 0 ? b.w : b.h);
    const from = across === 0 ? b.y : b.x;
    const to = from + (across === 0 ? b.h : b.w);
    if (to <= lo || from >= hi) return;
    if (end <= wanted) before = Math.max(before, end);
    if (start >= wanted) after = Math.min(after, start);
  });
  if (!Number.isFinite(before) || !Number.isFinite(after)) return out;
  const middle = (before + after) / 2;
  const axis = across === 0 ? "x" : "y";
  if (Math.abs(middle - wanted) > snapUnit(axis) / 2) return out;
  const shift = round2(middle - centre);
  out.off = across === 0 ? [shift, off[1]] : [off[0], shift];
  out.guides.push({
    span:
      across === 0
        ? [
            [middle, lo],
            [middle, hi],
          ]
        : [
            [lo, middle],
            [hi, middle],
          ],
  });
  return out;
}

// Whether `after` heads nowhere `before` was heading back from, on either axis.
function keepsHeading(before, after) {
  return [0, 1].every((k) => before[k] * after[k] > -AXIS_EPS);
}

// The vertex position nearest `target` whose segments to both neighbours run
// at a multiple of 45 degrees, without either segment turning back on the
// way it ran through `current`, so a route never doubles back on itself.
function octilinearVertex(prev, next, target, current) {
  let best = null;
  let bestDist = Infinity;
  for (const a of OCTILINEAR) {
    for (const b of OCTILINEAR) {
      const p = intersect(prev, a, next, b);
      if (
        !p ||
        !sameDirection(sub(p, prev), a) ||
        !sameDirection(sub(p, next), b) ||
        !keepsHeading(sub(current, prev), sub(p, prev)) ||
        !keepsHeading(sub(next, current), sub(next, p))
      )
        continue;
      const d = Math.hypot(p[0] - target[0], p[1] - target[1]);
      if (d < bestDist) {
        best = p;
        bestDist = d;
      }
    }
  }
  return best && [round2(best[0]), round2(best[1])];
}

function bundleOfRoute(routeId) {
  if (!lastGeometry) return null;
  for (const [id, bundle] of Object.entries(lastGeometry.bundles || {})) {
    if (Object.values(bundle.routes).includes(routeId))
      return { id, ...bundle };
  }
  return null;
}

// The routes a drag on one route moves: its whole bundle, unless Cmd/Ctrl is
// held.
function routeGroup(routeId, single) {
  const bundle = !single && bundleOfRoute(routeId);
  const ids = bundle ? Object.values(bundle.routes) : [routeId];
  const count = lastGeometry.routes[routeId].points.length;
  return ids.filter((id) => lastGeometry.routes[id].points.length === count);
}

/* ------------------------------ overlay ------------------------------- */

function previewSvg() {
  return el("preview").querySelector("svg");
}

function svgPoint(svg, event) {
  const ctm = svg.getScreenCTM();
  if (!ctm) return { x: 0, y: 0 };
  const p = new DOMPoint(event.clientX, event.clientY).matrixTransform(
    ctm.inverse(),
  );
  return { x: p.x, y: p.y };
}

function svgEl(tag, attrs, parent) {
  const node = document.createElementNS(SVG_NS, tag);
  Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, String(v)));
  if (parent) parent.append(node);
  return node;
}

function squareHandle(g, x, y, s, attrs) {
  return svgEl(
    "rect",
    { x: x - s / 2, y: y - s / 2, width: s, height: s, ...attrs },
    g,
  );
}

function handleClass(base, kind, id) {
  return "nfm-h " + base + (isFreeSelected(kind, id) ? " nfm-h-selected" : "");
}

function handleSize() {
  // Constant on screen whatever the zoom.
  return 9 / Math.max(currentScale(), 0.05);
}

function isFreeSelected(kind, id) {
  return freeSelected.some((s) => s.kind === kind && s.id === id);
}

function primarySelection() {
  return freeSelected[freeSelected.length - 1] || null;
}

function drawOverlay() {
  const svg = previewSvg();
  if (!svg) return;
  svg.querySelector("#nfm-overlay")?.remove();
  if (!lastGeometry) return;
  const free = editMode === "free-edit";
  if (free && engineView) return;
  const texts = Object.keys(lastGeometry.texts || {}).length > 0;
  if (!free && !(editMode === "select" && (selection || texts))) return;
  const g = svgEl("g", { id: "nfm-overlay" }, svg);
  const s = handleSize();
  if (free) drawFreeHandles(g, s);
  else if (selection) drawSelectionMarks(g, s, selection);
  drawTextHandles(g, s);
}

// Select mode marks its selection with the same shapes free edit uses, so a
// selected target looks the same in either mode.
function drawSelectionMarks(g, s, sel) {
  const geo = lastGeometry;
  if (sel.kind === "section" && geo.sections[sel.id]) {
    sectionOutline(g, s, geo.sections[sel.id].bbox);
    drawSpanHandles(g, s, sel.id);
  } else if (sel.kind === "station" && geo.stations[sel.id]) {
    const st = geo.stations[sel.id];
    svgEl(
      "circle",
      {
        cx: st.x,
        cy: st.y,
        r: s * 0.9,
        class: "nfm-h-station nfm-h-selected nfm-h-mark",
      },
      g,
    );
  } else if (sel.kind === "edge" || sel.kind === "line") {
    Object.entries(geo.routes)
      .filter(([id, r]) =>
        sel.kind === "edge" ? id === sel.route : r.line === sel.id,
      )
      .forEach(([, r]) => routeTrace(g, s, r.points));
  }
}

function sectionOutline(g, s, b) {
  svgEl(
    "rect",
    {
      x: b.x,
      y: b.y,
      width: b.w,
      height: b.h,
      class: "nfm-section-outline",
      "stroke-width": s / 3,
    },
    g,
  );
}

function routeTrace(g, s, pts) {
  svgEl(
    "polyline",
    {
      points: pts.map((p) => p.join(",")).join(" "),
      class: "nfm-route-trace",
      "stroke-width": s / 3,
    },
    g,
  );
}

function drawStationGrid(g, s) {
  const geo = lastGeometry;
  const anchor = Object.values(geo.stations)[0];
  if (!anchor || !geo.pitch) return;
  const { x: px, y: py } = geo.pitch;
  const pattern = svgEl(
    "pattern",
    {
      id: "nfm-grid-pattern",
      patternUnits: "userSpaceOnUse",
      width: px,
      height: py,
      x: anchor.x % px,
      y: anchor.y % py,
    },
    svgEl("defs", {}, g),
  );
  [
    [0, 0, 0.22],
    [px / 2, 0, 0.12],
    [0, py / 2, 0.12],
    [px / 2, py / 2, 0.12],
    [px, 0, 0.22],
    [0, py, 0.22],
    [px, py, 0.22],
  ].forEach(([cx, cy, r]) =>
    svgEl("circle", { cx, cy, r: s * r, class: "nfm-grid-dot" }, pattern),
  );
  svgEl(
    "rect",
    {
      x: geo.canvas.x || 0,
      y: geo.canvas.y || 0,
      width: geo.canvas.width,
      height: geo.canvas.height,
      fill: "url(#nfm-grid-pattern)",
      class: "nfm-grid",
    },
    g,
  );
}

function drawFreeHandles(g, s) {
  const geo = lastGeometry;
  drawStationGrid(g, s);
  Object.entries(geo.sections).forEach(([id, sec]) => {
    const b = sec.bbox;
    if (isFreeSelected("section", id)) sectionOutline(g, s, b);
    sectionEdgeStrips(b, s).forEach(([x, y, w, h, edge]) =>
      svgEl(
        "rect",
        {
          x,
          y,
          width: w,
          height: h,
          class: "nfm-h nfm-h-edge",
          "data-h": "section-resize",
          "data-edge": edge,
          "data-id": id,
        },
        g,
      ),
    );
  });
  const routes = freeSelected.filter((sel) => sel.kind === "route");
  routes.forEach((sel) => {
    const route = geo.routes[sel.id];
    if (route) drawRouteHandles(g, s, sel.id, route.points);
  });
  Object.entries(geo.legends || {}).forEach(([id, b]) => {
    svgEl(
      "rect",
      {
        x: b.x,
        y: b.y,
        width: b.w,
        height: b.h,
        class: handleClass("nfm-h-legend", "legend", id),
        "data-h": "legend",
        "data-id": id,
      },
      g,
    );
  });
  const logo = geo.logos && geo.logos.logo;
  if (logo && !logo.in_legend)
    svgEl(
      "rect",
      {
        x: logo.x,
        y: logo.y,
        width: logo.w,
        height: logo.h,
        class: handleClass("nfm-h-legend", "logo", "logo"),
        "data-h": "logo",
        "data-id": "logo",
      },
      g,
    );
  Object.entries(geo.junctions || {}).forEach(([id, j]) => {
    svgEl(
      "circle",
      {
        cx: j.x,
        cy: j.y,
        r: s * (isFreeSelected("junction", id) ? 0.75 : 0.5),
        class: handleClass("nfm-h-junction", "junction", id),
        "data-h": "junction",
        "data-id": id,
      },
      g,
    );
  });
  Object.entries(geo.stations).forEach(([id, st]) => {
    const selected = isFreeSelected("station", id);
    svgEl(
      "circle",
      {
        cx: st.x,
        cy: st.y,
        r: s * (selected ? 0.9 : 0.6),
        class: handleClass("nfm-h-station", "station", id),
        "data-h": "station",
        "data-id": id,
      },
      g,
    );
  });
  // Over the lines and stations: a port sits where its bundle leaves the
  // box, so a smaller mark would be lost under the lines.
  const shown = new Set(
    freeSelected.filter((sel) => sel.kind === "section").map((sel) => sel.id),
  );
  Object.entries(geo.ports).forEach(([id, p]) => {
    if (shown.has(p.section))
      svgEl(
        "circle",
        { cx: p.x, cy: p.y, r: s * 1.6, class: "nfm-port-ring" },
        g,
      );
    squareHandle(g, p.x, p.y, s * 1.5, {
      transform: `rotate(45 ${p.x} ${p.y})`,
      class: handleClass("nfm-h-port", "port", id),
      "data-h": "port",
      "data-id": id,
    });
  });
  // Drawn last: a resize handle can sit exactly on a port at a box edge.
  const primary = primarySelection();
  if (
    logo &&
    primary &&
    primary.kind === (logo.in_legend ? "legend" : "logo")
  ) {
    if (logo.in_legend)
      svgEl(
        "rect",
        {
          x: logo.x,
          y: logo.y,
          width: logo.w,
          height: logo.h,
          class: "nfm-logo-outline",
          "stroke-width": s / 3,
        },
        g,
      );
    logoResizeHandles(logo).forEach(([x, y, edge]) =>
      squareHandle(g, x, y, s, {
        class: "nfm-h nfm-h-resize",
        "data-h": "logo-resize",
        "data-edge": edge,
        "data-id": "logo",
      }),
    );
  }
  const legend = geo.legends && geo.legends.legend;
  if (legend && primary && primary.kind === "legend")
    sectionResizeHandles(legend).forEach(([x, y, edge]) =>
      squareHandle(g, x, y, s, {
        class: "nfm-h nfm-h-resize",
        "data-h": "legend-resize",
        "data-edge": edge,
        "data-id": "legend",
      }),
    );
  if (primary && primary.kind === "section" && geo.sections[primary.id])
    sectionResizeHandles(geo.sections[primary.id].bbox).forEach(
      ([x, y, edge]) =>
        squareHandle(g, x, y, s, {
          class: "nfm-h nfm-h-resize",
          "data-h": "section-resize",
          "data-edge": edge,
          "data-id": primary.id,
        }),
    );
}

function drawRouteHandles(g, s, id, pts) {
  routeTrace(g, s, pts);
  for (let i = 0; i + 1 < pts.length; i++) {
    squareHandle(
      g,
      (pts[i][0] + pts[i + 1][0]) / 2,
      (pts[i][1] + pts[i + 1][1]) / 2,
      s,
      {
        rx: s / 4,
        class: "nfm-h nfm-h-segment",
        "data-h": "segment",
        "data-id": id,
        "data-index": i,
      },
    );
  }
  for (let i = 1; i + 1 < pts.length; i++) {
    svgEl(
      "circle",
      {
        cx: pts[i][0],
        cy: pts[i][1],
        r: s * 0.45,
        class: "nfm-h nfm-h-vertex",
        "data-h": "vertex",
        "data-id": id,
        "data-index": i,
      },
      g,
    );
  }
}

// Grab strips along a section's border: each edge resizes that edge, each
// corner both of its edges.
function sectionEdgeStrips(b, s) {
  const { x, y, w, h } = b;
  const half = s / 2;
  return [
    [x, y - half, w, s, "n"],
    [x, y + h - half, w, s, "s"],
    [x - half, y, s, h, "w"],
    [x + w - half, y, s, h, "e"],
    [x - half, y - half, s, s, "nw"],
    [x + w - half, y - half, s, s, "ne"],
    [x - half, y + h - half, s, s, "sw"],
    [x + w - half, y + h - half, s, s, "se"],
  ];
}

// A section's header (number badge or title) grabs the section to move it.
function sectionHeaderAt(target) {
  const el = target.closest("[data-section-id]");
  if (!el || target.closest("[data-station-id]")) return null;
  if (el.tagName.toLowerCase() === "rect") return null;
  return el.getAttribute("data-section-id");
}

// The section under a point (the smallest, where boxes overlap): a drag
// inside it moves it and a click selects it.
function sectionAt(p) {
  let best = null;
  Object.entries(lastGeometry.sections).forEach(([id, sec]) => {
    const b = sec.bbox;
    const inside =
      p.x >= b.x && p.x <= b.x + b.w && p.y >= b.y && p.y <= b.y + b.h;
    if (inside && (!best || b.w * b.h < best.area))
      best = { id, area: b.w * b.h };
  });
  return best ? best.id : null;
}

function sectionResizeHandles(b) {
  const { x, y, w, h } = b;
  return [
    [x, y, "nw"],
    [x + w / 2, y, "n"],
    [x + w, y, "ne"],
    [x + w, y + h / 2, "e"],
    [x + w, y + h, "se"],
    [x + w / 2, y + h, "s"],
    [x, y + h, "sw"],
    [x, y + h / 2, "w"],
  ];
}

function logoResizeHandles(b) {
  const { x, y, w, h } = b;
  return [
    [x, y, "nw"],
    [x + w, y, "ne"],
    [x + w, y + h, "se"],
    [x, y + h, "sw"],
  ];
}

// The logo keeps its aspect ratio: the corner drag's larger stretch wins,
// pinning the opposite corner.
function resizedLogo(b, edge, dx, dy) {
  const sx = edge.includes("w") ? -1 : 1;
  const sy = edge.includes("n") ? -1 : 1;
  const minFactor = 0.1 / b.scale;
  const factor = Math.max(
    minFactor,
    Math.max((b.w + sx * dx) / b.w, (b.h + sy * dy) / b.h),
  );
  const w = b.w * factor;
  const h = b.h * factor;
  return {
    x: sx < 0 ? b.x + b.w - w : b.x,
    y: sy < 0 ? b.y + b.h - h : b.y,
    w,
    h,
    scale: Math.round(b.scale * factor * 1000) / 1000,
  };
}

/* ------------------------------ dragging ------------------------------ */

function onOverlayPointerDown(e) {
  const svg = previewSvg();
  if (!svg || e.button !== 0) return;
  if (placingText) {
    startDrag(e, { kind: "text-place" });
    return;
  }
  const handle = e.target.closest("[data-h]");
  if (editMode === "free-edit" && engineView) return;
  const text = textTarget(e.target);
  if (text) {
    // startDrag cancels the pointerdown, so focus would never leave the
    // editor and it would keep editing the previous box.
    closeInlineText();
    startDrag(e, text);
    return;
  }
  if (editMode === "free-edit") {
    const section =
      !handle &&
      !e.shiftKey &&
      lastGeometry &&
      !e.target.closest("[data-route-id]") &&
      (sectionHeaderAt(e.target) || sectionAt(svgPoint(svg, e)));
    const routeEl = !handle && e.target.closest("[data-route-id]");
    const route =
      routeEl &&
      lastGeometry &&
      lastGeometry.routes[routeEl.getAttribute("data-route-id")];
    if (handle) {
      startDrag(e, {
        kind: handle.dataset.h,
        id: handle.dataset.id,
        edge: handle.dataset.edge,
        index: Number(handle.dataset.index),
      });
    } else if (route) {
      startDrag(e, {
        kind: "segment",
        id: routeEl.getAttribute("data-route-id"),
        index: nearestSegment(route.points, svgPoint(svg, e)),
      });
    } else if (section) {
      startDrag(e, { kind: "section-move", id: section });
    } else if (!e.target.closest("[data-route-id]")) {
      startDrag(e, { kind: "marquee" });
    }
    return;
  }
  if (editMode !== "select" || !lastGeometry) return;
  if (handle && handle.dataset.h === "span") {
    startDrag(e, {
      kind: "span",
      id: handle.dataset.id,
      edge: handle.dataset.edge,
    });
    return;
  }
  const sectionEl = e.target.closest("[data-section-id]");
  const id = sectionEl && sectionEl.getAttribute("data-section-id");
  if (
    id &&
    lastGeometry.sections[id] &&
    !e.target.closest("[data-station-id], [data-line-id]")
  )
    startDrag(e, { kind: "grid-move", id });
}

// Which segment of a polyline a point is closest to, so a press anywhere on a
// line grabs the stretch under the pointer.
function nearestSegment(pts, p) {
  let best = 0;
  let bestDist = Infinity;
  for (let i = 0; i + 1 < pts.length; i++) {
    const [ax, ay] = pts[i];
    const [bx, by] = pts[i + 1];
    const ux = bx - ax;
    const uy = by - ay;
    const len = ux * ux + uy * uy || 1;
    const t = Math.max(
      0,
      Math.min(1, ((p.x - ax) * ux + (p.y - ay) * uy) / len),
    );
    const d = Math.hypot(p.x - (ax + t * ux), p.y - (ay + t * uy));
    if (d < bestDist) {
      best = i;
      bestDist = d;
    }
  }
  return best;
}

// A drag reads the live preview SVG at every step: a render that lands
// mid-drag replaces the element, and the old one has no screen transform.
function startDrag(e, target) {
  e.preventDefault();
  const svg = previewSvg();
  const grid = target.kind === "grid-move" || target.kind === "span";
  dragState = {
    ...target,
    pointerId: e.pointerId,
    startClient: { x: e.clientX, y: e.clientY },
    start: svgPoint(svg, e),
    additive: e.shiftKey,
    moved: false,
    tracks: grid ? { x: gridTracks("x"), y: gridTracks("y") } : null,
  };
}

function onOverlayPointerMove(e) {
  if (!dragState || e.pointerId !== dragState.pointerId) return;
  if (!dragState.moved) {
    const dx = e.clientX - dragState.startClient.x;
    const dy = e.clientY - dragState.startClient.y;
    if (Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return;
    dragState.moved = true;
    try {
      el("preview").setPointerCapture(e.pointerId);
    } catch (_) {}
  }
  e.preventDefault();
  dragState.free = e.altKey;
  dragState.single = e.metaKey || e.ctrlKey;
  const svg = previewSvg();
  if (!svg) return;
  dragState.pointer = svgPoint(svg, e);
  if (dragState.frame) return;
  dragState.frame = requestAnimationFrame(() => {
    if (!dragState) return;
    dragState.frame = 0;
    const live = previewSvg();
    if (live) drawGhost(live, dragState.pointer);
  });
}

function cancelDrag() {
  if (!dragState) return;
  const { pointerId, frame } = dragState;
  dragState = null;
  if (frame) cancelAnimationFrame(frame);
  previewSvg()?.querySelector("#nfm-ghost")?.remove();
  const preview = el("preview");
  if (preview.hasPointerCapture(pointerId))
    preview.releasePointerCapture(pointerId);
}

function onOverlayPointerUp(e) {
  if (!dragState || e.pointerId !== dragState.pointerId) return;
  const drag = dragState;
  cancelDrag();
  const svg = previewSvg();
  if (!drag.moved) return;
  suppressNextClick = true;
  drag.free = e.altKey;
  drag.single = e.metaKey || e.ctrlKey;
  const p = svg ? svgPoint(svg, e) : drag.start;
  if (drag.kind === "marquee") {
    selectInMarquee(drag, p);
    return;
  }
  const result = dragResult(drag, p);
  if (!result) return;
  if (result.text) applyTextDrop(result.text);
  else if (result.grid) applyGridDrop(result.grid);
  else sendGesture(result.gestures);
}

function resizedBox(b, edge, dx, dy) {
  let { x, y, w, h } = b;
  const min = 10;
  if (edge.includes("w")) {
    const nx = Math.min(x + dx, x + w - min);
    w += x - nx;
    x = nx;
  }
  if (edge.includes("e")) w = Math.max(min, w + dx);
  if (edge.includes("n")) {
    const ny = Math.min(y + dy, y + h - min);
    h += y - ny;
    y = ny;
  }
  if (edge.includes("s")) h = Math.max(min, h + dy);
  return { x: round2(x), y: round2(y), w: round2(w), h: round2(h) };
}

// Edges of the other sections that a dragged box's edges can lock onto.
function alignmentTargets(exclude) {
  const xs = [];
  const ys = [];
  Object.entries(lastGeometry.sections).forEach(([id, sec]) => {
    if (exclude.has(id)) return;
    const b = sec.bbox;
    xs.push({ v: b.x, box: b }, { v: b.x + b.w, box: b });
    ys.push({ v: b.y, box: b }, { v: b.y + b.h, box: b });
  });
  return { xs, ys };
}

// Per axis, the nearest other-section edge within reach of any of `edges`:
// the shift onto it and the guide to draw, or null.
function nearestEdges(edges, exclude) {
  const tol = ALIGN_SNAP_PX / Math.max(currentScale(), 0.05);
  const targets = alignmentTargets(exclude);
  const out = {};
  [
    ["x", targets.xs],
    ["y", targets.ys],
  ].forEach(([axis, candidates]) => {
    let best = null;
    edges[axis].forEach((v) =>
      candidates.forEach((t) => {
        const d = t.v - v;
        if (Math.abs(d) <= tol && (!best || Math.abs(d) < Math.abs(best.d)))
          best = { d, t };
      }),
    );
    out[axis] = best && {
      d: best.d,
      guide: { axis, v: best.t.v, box: best.t.box },
    };
  });
  return out;
}

// The delta a drag ends on, per axis: its moving edges (`edgesAt(delta)`)
// lock onto another section's edge within reach of where the cursor puts
// them, else of where the grid snap puts them, else take the snap. Reaching
// from the cursor lets an edge meet one that sits off its own snap grid.
function alignedDelta(edgesAt, raw, snapped, exclude, free) {
  const delta = snapped.slice();
  const guides = [];
  if (free) return { delta, guides };
  const fromCursor = nearestEdges(edgesAt(raw), exclude);
  const fromSnap = nearestEdges(edgesAt(snapped), exclude);
  ["x", "y"].forEach((axis, k) => {
    const [base, hit] = fromCursor[axis]
      ? [raw, fromCursor[axis]]
      : [snapped, fromSnap[axis]];
    if (!hit) return;
    delta[k] = round2(base[k] + hit.d);
    guides.push(hit.guide);
  });
  return { delta, guides };
}

function boxEdges(b) {
  return { x: [b.x, b.x + b.w], y: [b.y, b.y + b.h] };
}

// The gestures (or grid drop) a drag ends in, plus what its ghost shows.
function dragResult(drag, p) {
  const geo = lastGeometry;
  if (!geo) return null;
  if (drag.kind.startsWith("text")) return textDragResult(drag, p);
  const rawDx = p.x - drag.start.x;
  const rawDy = p.y - drag.start.y;
  const free = drag.free;
  switch (drag.kind) {
    case "section-move":
    case "station":
    case "port":
    case "junction":
    case "legend":
    case "logo":
      return groupMove(drag, rawDx, rawDy, free);
    case "logo-resize": {
      const logo = geo.logos && geo.logos.logo;
      if (!logo) return null;
      const box = resizedLogo(logo, drag.edge, rawDx, rawDy);
      const gestures = [{ op: "logo_scale", logo: "logo", after: box.scale }];
      // A standalone logo grows from its top-left corner; any other dragged
      // corner moves it too, so the opposite corner stays put.
      if (!logo.in_legend && (box.x !== logo.x || box.y !== logo.y))
        gestures.push({
          op: "move_logo",
          logo: "logo",
          after: [round2(box.x), round2(box.y)],
        });
      return { gestures, boxes: [box] };
    }
    case "legend-resize": {
      const legend = geo.legends && geo.legends.legend;
      if (!legend) return null;
      const box = resizedBox(legend, drag.edge, rawDx, rawDy);
      // A side the drag leaves alone keeps its own size, or keeps fitting
      // the entries, so widening a legend into one row lets it get shorter.
      const after = [
        /[ew]/.test(drag.edge) ? box.w : legend.size[0],
        /[ns]/.test(drag.edge) ? box.h : legend.size[1],
      ];
      const gestures = [{ op: "legend_size", legend: "legend", after }];
      if (box.x !== legend.x || box.y !== legend.y)
        gestures.push({
          op: "move_legend",
          legend: "legend",
          after: [box.x, box.y],
        });
      return { gestures, boxes: [box] };
    }
    case "section-resize": {
      const b = sectionBox(drag.id);
      const movingEdges = ([dx, dy]) => {
        const r = resizedBox(b, drag.edge, dx, dy);
        return {
          x: [
            drag.edge.includes("w") ? r.x : null,
            drag.edge.includes("e") ? r.x + r.w : null,
          ].filter((v) => v !== null),
          y: [
            drag.edge.includes("n") ? r.y : null,
            drag.edge.includes("s") ? r.y + r.h : null,
          ].filter((v) => v !== null),
        };
      };
      // The cursor's delta as far as the minimum size lets the edge go, so a
      // lock measured from the clamped edge is one the box can reach.
      const reached = resizedBox(b, drag.edge, rawDx, rawDy);
      const cursor = [
        drag.edge.includes("w") ? reached.x - b.x : reached.w - b.w,
        drag.edge.includes("n") ? reached.y - b.y : reached.h - b.h,
      ];
      const { delta, guides } = alignedDelta(
        movingEdges,
        cursor,
        [snapDelta(rawDx, "x", free), snapDelta(rawDy, "y", free)],
        new Set([drag.id]),
        free,
      );
      const box = resizedBox(b, drag.edge, delta[0], delta[1]);
      const landed = movingEdges(delta);
      return {
        gestures: [{ op: "section_bbox", section: drag.id, after: box }],
        boxes: [box],
        guides: guides.filter((g) =>
          landed[g.axis].some((v) => Math.abs(v - g.v) < AXIS_EPS),
        ),
      };
    }
    case "segment": {
      drag = { ...drag, index: runThrough(drag, rawDx, rawDy) ?? drag.index };
      const slid = endRunSlide(drag, rawDx, rawDy, free);
      if (slid) return slid;
      const pts = geo.routes[drag.id].points;
      const through = throughJunctions(drag.id, drag.index);
      let off = segmentOffset(through.pts, through.index, rawDx, rawDy, free);
      const i = drag.index;
      const gap = centreInGap(
        routeGroup(drag.id, drag.single),
        i,
        off,
        [rawDx, rawDy],
        free,
      );
      off = gap.off;
      const fan = alignToFan(drag.id, i, off, free);
      off = fan.off;
      const pushed = pushedJunctions(routeGroup(drag.id, drag.single), i, off);
      const lines = routeGroup(drag.id, drag.single).map((rid) => {
        const route = geo.routes[rid];
        return route.points.map((q, k) => {
          if (k === i || k === i + 1) return add(q, off);
          const end =
            k === 0
              ? route.source
              : k === route.points.length - 1 && route.target;
          return pushed.at[end] || q;
        });
      });
      return {
        gestures: [
          ...pushed.gestures,
          {
            op: "shift_segment",
            route: drag.id,
            index: i,
            offset: off.map(round2),
            single: Boolean(drag.single),
          },
        ],
        lines,
        guides: [...gap.guides, ...fan.guides],
      };
    }
    case "vertex": {
      const pts = geo.routes[drag.id].points;
      const i = drag.index;
      const slid = cornerSlide(pts, i, rawDx, rawDy);
      if (slid !== null)
        return dragResult({ ...drag, kind: "segment", index: slid }, p);
      const target = [pts[i][0] + rawDx, pts[i][1] + rawDy];
      const chosen = octilinearVertex(pts[i - 1], pts[i + 1], target, pts[i]);
      if (!chosen) return null;
      const delta = sub(chosen, pts[i]);
      const gestures = [];
      for (const rid of routeGroup(drag.id, drag.single)) {
        const own = geo.routes[rid].points.map((q) => [q[0], q[1]]);
        const want = add(own[i], delta);
        const placed =
          rid === drag.id
            ? want
            : octilinearVertex(own[i - 1], own[i + 1], want, own[i]);
        if (!placed) return null;
        own[i] = [round2(placed[0]), round2(placed[1])];
        gestures.push({ op: "route_shape", route: rid, after: own });
      }
      return { gestures, lines: gestures.map((g) => g.after) };
    }
    case "grid-move": {
      const cell = gridCellAt(drag.tracks, p);
      return cell ? { grid: { kind: "move", id: drag.id, cell } } : null;
    }
    case "span":
      return {
        grid: {
          kind: "span",
          id: drag.id,
          ...spanAt(drag.tracks, drag.id, drag.edge, p),
        },
      };
    default:
      return null;
  }
}

// Move every selected section, station and port when the grabbed one is
// selected; otherwise just the grabbed one. Straight lines win over tidy
// boxes: a move first lines up the lines it drags with their fixed far runs,
// and sections lock onto other sections' edges only on an axis no line
// claimed.
function groupMove(drag, rawDx, rawDy, free) {
  const grabbed = { kind: HANDLE_KINDS[drag.kind], id: drag.id };
  const movable = freeSelected.filter((s) => s.kind !== "route");
  const group = isFreeSelected(grabbed.kind, grabbed.id) ? movable : [grabbed];
  let dx = snapDelta(rawDx, "x", free);
  let dy = snapDelta(rawDy, "y", free);
  drag.moving ||= movingNodes(group);
  const straight = straightenLines(drag.moving, dx, dy, free);
  dx = straight.dx;
  dy = straight.dy;
  let guides = straight.guides;
  const lined = stationAligned(
    drag.moving,
    [rawDx, rawDy],
    [dx, dy],
    straight.claimed,
    free,
  );
  dx = lined.delta[0];
  dy = lined.delta[1];
  guides = guides.concat(lined.guides);
  const sections = group.filter((s) => s.kind === "section");
  if (sections.length) {
    const boxes = sections.map((s) => sectionBox(s.id));
    const movedEdges = ([mx, my]) => {
      const edges = { x: [], y: [] };
      boxes.forEach((b) => {
        const moved = boxEdges({ ...b, x: b.x + mx, y: b.y + my });
        if (!straight.claimed.x) edges.x.push(...moved.x);
        if (!straight.claimed.y) edges.y.push(...moved.y);
      });
      return edges;
    };
    const align = alignedDelta(
      movedEdges,
      [rawDx, rawDy],
      [dx, dy],
      new Set(sections.map((s) => s.id)),
      free,
    );
    // A lock can land within straightening reach that the snapped delta
    // missed; straight lines win there too.
    const settled = straightenLines(drag.moving, ...align.delta, free);
    dx = settled.dx;
    dy = settled.dy;
    guides = settled.guides.concat(
      align.guides.filter((g) => !settled.claimed[g.axis]),
    );
  }
  if (group.length === 1 && group[0].kind === "port") {
    const seated = portOnEdge(group[0].id, dx, dy);
    if (seated) {
      const result = moveGestures(group, seated.dx, seated.dy, [
        ...guides,
        ...seated.guides,
      ]);
      return { ...result, lines: seated.lines };
    }
  }
  return moveGestures(group, dx, dy, guides);
}

const PORT_OUTWARD = {
  left: [-1, 0],
  right: [1, 0],
  top: [0, -1],
  bottom: [0, 1],
};

// A dragged port stays on its section's box outline: it lands on the edge
// nearest the cursor. On another side than it was drawn on, the preview
// shows its lines meeting that side square, as the render will draw them.
function portOnEdge(id, dx, dy) {
  const port = lastGeometry.ports[id];
  const b = port && sectionBox(port.section);
  if (!b) return null;
  const pos = nodePosition("port", id);
  const want = [pos[0] + dx, pos[1] + dy];
  const edges = boxEdges(b);
  const gaps = {
    left: Math.abs(want[0] - edges.x[0]),
    right: Math.abs(edges.x[1] - want[0]),
    top: Math.abs(want[1] - edges.y[0]),
    bottom: Math.abs(edges.y[1] - want[1]),
  };
  const side = Object.keys(gaps).reduce((a, k) => (gaps[k] < gaps[a] ? k : a));
  const across = side === "left" || side === "right" ? "x" : "y";
  const level = edges[across][side === "left" || side === "top" ? 0 : 1];
  const [x0, x1] = edges.x;
  const [y0, y1] = edges.y;
  const x = Math.min(Math.max(want[0], x0), x1);
  const y = Math.min(Math.max(want[1], y0), y1);
  const at = across === "x" ? [level, y] : [x, level];
  const edge =
    across === "x"
      ? [
          [level, y0],
          [level, y1],
        ]
      : [
          [x0, level],
          [x1, level],
        ];
  const out = {
    dx: round2(at[0] - pos[0]),
    dy: round2(at[1] - pos[1]),
    guides: [{ span: edge }],
    lines: [],
  };
  if (side === port.side) return out;
  const n = PORT_OUTWARD[side];
  const axis = n[0] ? 0 : 1;
  Object.values(lastGeometry.routes).forEach((route) => {
    if (route.source !== id && route.target !== id) return;
    const pts =
      route.source === id ? [...route.points].reverse() : route.points;
    if (route.inter_section) {
      out.lines.push([at, [at[0] + n[0] * 30, at[1] + n[1] * 30]]);
      return;
    }
    const head = pts.slice(0, -1);
    let k = head.length - 1;
    while (k >= 1 && Math.abs(head[k - 1][1 - axis] - head[k][1 - axis]) > 0.01)
      k--;
    const near = [at[0] - n[0] * 12, at[1] - n[1] * 12];
    out.lines.push([...head.slice(0, k + 1), near, at]);
  });
  return out;
}

// Per axis no straight line claimed, a moved station locks onto the
// coordinate of another station in its section within reach of where the cursor puts it, else within
// half a snap step of where the grid snap puts it, so stations line up in a
// column or row even when the other one sits off the grid.
function stationAligned(moving, raw, snapped, claimed, free) {
  const out = { delta: snapped.slice(), guides: [] };
  if (free) return out;
  const stations = lastGeometry.stations;
  const own = [...moving]
    .filter((id) => stations[id])
    .map((id) => stations[id]);
  if (!own.length) return out;
  const homes = new Set(own.map((st) => st.section));
  const others = Object.entries(stations)
    .filter(([id, st]) => !moving.has(id) && homes.has(st.section))
    .map(([, st]) => [st.x, st.y]);
  const cursorReach = ALIGN_SNAP_PX / Math.max(currentScale(), 0.05);
  const hits = [];
  ["x", "y"].forEach((axis, k) => {
    if (claimed[axis]) return;
    const nearest = (delta, reach) => {
      let best = null;
      own.forEach((st) => {
        const at = [st.x + delta[0], st.y + delta[1]];
        others.forEach((o) => {
          const d = o[k] - at[k];
          if (Math.abs(d) <= reach && (!best || Math.abs(d) < Math.abs(best.d)))
            best = { d, st, o };
        });
      });
      return best && { ...best, base: delta[k] };
    };
    const hit =
      nearest(raw, cursorReach) ||
      nearest(snapped, snapUnit(axis) / 2 - AXIS_EPS);
    if (!hit) return;
    out.delta[k] = round2(hit.base + hit.d);
    hits.push(hit);
  });
  out.guides = hits.map((h) => ({
    span: [[h.st.x + out.delta[0], h.st.y + out.delta[1]], h.o],
  }));
  return out;
}

// The nodes a move of *group* takes along: the selected nodes, and what each
// moved section carries as the renderer decides it.
function movingNodes(group) {
  const moving = new Set();
  group.forEach((s) => {
    if (s.kind === "section")
      (lastGeometry.sections[s.id]?.carried || []).forEach((id) =>
        moving.add(id),
      );
    else if (NODE_KINDS.includes(s.kind)) moving.add(s.id);
  });
  return moving;
}

// A move prefers a position where a line it drags runs straight into the
// fixed run at that line's far end: within half a snap step of one, it takes
// it, so a line is never left with a tiny kink. Lines between two moving
// nodes keep their shape and are ignored.
function straightenLines(moving, dx, dy, free) {
  const out = { dx, dy, guides: [], claimed: { x: false, y: false } };
  if (free || !moving.size) return out;
  const best = { x: null, y: null };
  Object.values(lastGeometry.routes).forEach((route) => {
    const pts = route.points;
    if (pts.length < 2) return;
    const fromMoving = moving.has(route.source);
    if (fromMoving === moving.has(route.target)) return;
    const end = fromMoving ? pts[0] : pts[pts.length - 1];
    const [a, b] = fromMoving
      ? [pts[pts.length - 1], pts[pts.length - 2]]
      : [pts[0], pts[1]];
    const consider = (axis, k, move) => {
      const d = a[k] - (end[k] + move);
      const reach = snapUnit(axis) / 2;
      if (Math.abs(d) >= reach) return;
      if (!best[axis] || Math.abs(d) < Math.abs(best[axis].d))
        best[axis] = { d, from: a, end };
    };
    if (Math.abs(a[1] - b[1]) < AXIS_EPS) consider("y", 1, dy);
    if (Math.abs(a[0] - b[0]) < AXIS_EPS) consider("x", 0, dx);
  });
  if (best.y) out.dy = round2(dy + best.y.d);
  if (best.x) out.dx = round2(dx + best.x.d);
  ["x", "y"].forEach((axis) => {
    const hit = best[axis];
    if (!hit) return;
    out.claimed[axis] = true;
    if (Math.abs(hit.d) >= AXIS_EPS || Math.abs(out[`d${axis}`]) >= AXIS_EPS)
      out.guides.push({
        span: [hit.from, [hit.end[0] + out.dx, hit.end[1] + out.dy]],
      });
  });
  return out;
}

function moveGestures(group, dx, dy, guides = []) {
  const gestures = [];
  const boxes = [];
  const points = [];
  group.forEach((s) => {
    if (s.kind === "section") {
      const b = sectionBox(s.id);
      const origin = sectionMoveOrigin(s.id);
      if (!b || !origin) return;
      gestures.push({
        op: "move_section",
        section: s.id,
        after: [round2(origin[0] + dx), round2(origin[1] + dy)],
      });
      boxes.push({ ...b, x: b.x + dx, y: b.y + dy });
    } else {
      const pos = nodePosition(s.kind, s.id);
      if (!pos) return;
      const after = [round2(pos[0] + dx), round2(pos[1] + dy)];
      gestures.push({ op: KINDS[s.kind].op, [s.kind]: s.id, after });
      const entry = geometryEntry(s.kind, s.id);
      if (s.kind === "legend" || s.kind === "logo")
        boxes.push({ x: after[0], y: after[1], w: entry.w, h: entry.h });
      else points.push(after);
    }
  });
  return { gestures, boxes, points, guides };
}

function drawGhost(svg, p) {
  const drag = dragState;
  svg.querySelector("#nfm-ghost")?.remove();
  const g = svgEl("g", { id: "nfm-ghost" }, svg);
  const s = handleSize();
  if (drag.tracks) {
    drawGridGhost(g, drag, p, s);
    return;
  }
  if (drag.kind === "marquee") {
    const r = marqueeRect(drag, p);
    svgEl("rect", { ...r, class: "nfm-marquee", "stroke-width": s / 4 }, g);
    return;
  }
  const result = dragResult(drag, p);
  if (!result) return;
  (result.boxes || []).forEach((b) =>
    svgEl(
      "rect",
      {
        x: b.x,
        y: b.y,
        width: b.w,
        height: b.h,
        class: "nfm-ghost",
        "stroke-width": s / 3,
      },
      g,
    ),
  );
  (result.lines || []).forEach((pts) =>
    svgEl(
      "polyline",
      {
        points: pts.map((q) => q.join(",")).join(" "),
        class: "nfm-ghost",
        "stroke-width": s / 2,
      },
      g,
    ),
  );
  (result.points || []).forEach(([x, y]) =>
    svgEl(
      "circle",
      { cx: x, cy: y, r: s, class: "nfm-ghost", "stroke-width": s / 3 },
      g,
    ),
  );
  (result.guides || []).forEach((guide) =>
    drawGuide(g, guide, result.boxes || [], s),
  );
}

function drawGuide(g, guide, boxes, s) {
  const attrs = { class: "nfm-guide", "stroke-width": s / 4 };
  if (guide.span) {
    const [p, q] = guide.span;
    svgEl("line", { x1: p[0], y1: p[1], x2: q[0], y2: q[1], ...attrs }, g);
    return;
  }
  const spans = [guide.box, ...boxes];
  if (guide.axis === "x") {
    const y0 = Math.min(...spans.map((b) => b.y)) - s;
    const y1 = Math.max(...spans.map((b) => b.y + b.h)) + s;
    svgEl("line", { x1: guide.v, y1: y0, x2: guide.v, y2: y1, ...attrs }, g);
  } else {
    const x0 = Math.min(...spans.map((b) => b.x)) - s;
    const x1 = Math.max(...spans.map((b) => b.x + b.w)) + s;
    svgEl("line", { x1: x0, y1: guide.v, x2: x1, y2: guide.v, ...attrs }, g);
  }
}

function marqueeRect(drag, p) {
  return {
    x: Math.min(drag.start.x, p.x),
    y: Math.min(drag.start.y, p.y),
    width: Math.abs(p.x - drag.start.x),
    height: Math.abs(p.y - drag.start.y),
  };
}

function selectInMarquee(drag, p) {
  const r = marqueeRect(drag, p);
  const inside = (x, y) =>
    x >= r.x && x <= r.x + r.width && y >= r.y && y <= r.y + r.height;
  const hits = [];
  NODE_KINDS.forEach((kind) =>
    Object.entries(lastGeometry[KINDS[kind].table] || {}).forEach(([id, n]) => {
      if (inside(n.x, n.y)) hits.push({ kind, id });
    }),
  );
  Object.entries(lastGeometry.sections).forEach(([id, sec]) => {
    const b = sec.bbox;
    if (inside(b.x, b.y) && inside(b.x + b.w, b.y + b.h))
      hits.push({ kind: "section", id });
  });
  const base = drag.additive ? freeSelected : [];
  setFreeSelection([
    ...base,
    ...hits.filter(
      (h) => !base.some((s) => s.kind === h.kind && s.id === h.id),
    ),
  ]);
}

/* ----------------------- free-edit clicks and keys --------------------- */

function onFreeEditClick(e) {
  if (engineView) return;
  const svg = previewSvg();
  const inside = svg && !e.shiftKey && sectionAt(svgPoint(svg, e));
  const hit =
    clickTarget(e.target) || (inside && { kind: "section", id: inside });
  if (!hit) {
    if (!e.shiftKey) setFreeSelection([]);
    return;
  }
  if (!e.shiftKey) {
    setFreeSelection([hit]);
    return;
  }
  const rest = freeSelected.filter(
    (s) => !(s.kind === hit.kind && s.id === hit.id),
  );
  setFreeSelection(rest.length === freeSelected.length ? [...rest, hit] : rest);
}

function clickTarget(target) {
  const handle = target.closest("[data-h]");
  const kind = handle && HANDLE_KINDS[handle.dataset.h];
  if (kind) return { kind, id: handle.dataset.id };
  const header = sectionHeaderAt(target);
  if (header && lastGeometry.sections[header])
    return { kind: "section", id: header };
  const routeEl = target.closest("[data-route-id]");
  if (routeEl)
    return { kind: "route", id: routeEl.getAttribute("data-route-id") };
  return null;
}

function setFreeSelection(selected) {
  freeSelected = selected;
  selectedText = null;
  drawOverlay();
  renderPropPanel();
}

function isTypingTarget(target) {
  return Boolean(
    target &&
    (target.closest("input, textarea, select, [contenteditable]") ||
      target.closest(".CodeMirror")),
  );
}

function shownSvg() {
  return engineView && lastEngineSvg ? lastEngineSvg : lastSvg;
}

// Show the engine's layout in place of the hand-edited one; the edits stay
// as they are and come back when the view is turned off.
function setEngineView(on) {
  engineView = on && editMode === "free-edit";
  el("btn-engine-view").setAttribute("aria-pressed", String(engineView));
  el("preview").classList.toggle("engine-view", engineView);
  if (engineView && !lastEngineSvg) {
    doRender();
    return;
  }
  if (!lastSvg) return;
  el("preview").innerHTML = shownSvg();
  applyZoom();
  highlightSelection();
}

// Arrow keys nudge the selection by half a station pitch; Shift moves a whole
// pitch and Alt a single pixel. E flips to the engine's layout and back.
function onFreeEditKey(e) {
  if (editMode !== "free-edit" || isTypingTarget(e.target)) return;
  if (e.key.toLowerCase() === "e" && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    setEngineView(!engineView);
    return;
  }
  if (!freeSelected.length || engineView) return;
  const dir = {
    ArrowLeft: [-1, 0],
    ArrowRight: [1, 0],
    ArrowUp: [0, -1],
    ArrowDown: [0, 1],
  }[e.key];
  if (!dir) return;
  const group = freeSelected.filter((s) => s.kind !== "route");
  if (!group.length) return;
  e.preventDefault();
  const step = (axis) => (e.altKey ? 1 : snapUnit(axis) * (e.shiftKey ? 2 : 1));
  const straight = straightenLines(
    movingNodes(group),
    dir[0] * step("x"),
    dir[1] * step("y"),
    e.altKey,
  );
  const dx = dir[0] ? straight.dx : 0;
  const dy = dir[1] ? straight.dy : 0;
  sendGesture(moveGestures(group, dx, dy).gestures);
}

// The `after` that puts a target back where the engine drew it; the worker
// drops an edit whose after equals its before.
function resetGestures(kind, id) {
  const entry = geometryEntry(kind, id, lastBaseline);
  if (!entry) return [];
  if (kind === "section")
    return [
      { op: "move_section", section: id, after: [entry.bbox.x, entry.bbox.y] },
      { op: "section_bbox", section: id, after: entry.bbox },
    ];
  if (kind === "route")
    return [{ op: "route_shape", route: id, after: entry.points }];
  const move = { op: KINDS[kind].op, [kind]: id, after: [entry.x, entry.y] };
  if (kind === "legend")
    return [move, { op: "legend_size", legend: id, after: [null, null] }];
  if (kind === "logo")
    return [move, { op: "logo_scale", logo: id, after: entry.scale }];
  if (kind === "station" && entry.label_side)
    return [move, { op: "label_side", station: id, after: entry.label_side }];
  return [move];
}

// The ops beyond a kind's move that also edit it.
const EXTRA_OPS = {
  section: ["section_bbox"],
  station: ["label_side"],
  legend: ["legend_size"],
  logo: ["logo_scale"],
};

function hasEdits(kind, id) {
  const ops = [KINDS[kind].op, ...(EXTRA_OPS[kind] || [])];
  return freeEdits.some((e) => editTarget(e) === id && ops.includes(e.op));
}

function renderFreeProps(body) {
  if (freeSelected.length > 1) {
    renderGroupProps(body);
    return;
  }
  const sel = primarySelection();
  const entry = sel && geometryEntry(sel.kind, sel.id);
  if (!entry) return;
  if (sel.kind === "legend") {
    renderLegendProps(body, entry);
    return;
  }
  if (sel.kind === "logo") {
    renderLogoProps(body, entry);
    return;
  }
  body.append(idRow(sel.id));
  if (sel.kind === "section") {
    const b = entry.bbox;
    body.append(
      propRow(
        "Position x, y (moves its content)",
        numberInputs([b.x, b.y], ([x, y]) =>
          sendGesture({ op: "move_section", section: sel.id, after: [x, y] }),
        ),
      ),
      propRow(
        "Size w, h",
        numberInputs([b.w, b.h], ([w, h]) => {
          const { x, y } = geometryEntry("section", sel.id).bbox;
          sendGesture({
            op: "section_bbox",
            section: sel.id,
            after: { x, y, w, h },
          });
        }),
      ),
      actionControl("Fit box to content", () =>
        sendGesture({ op: "fit_section", section: sel.id }),
      ),
    );
    if (findSectionBlock(sel.id))
      body.append(propRow("Direction", directionControl(sel.id)));
    const ports = Object.values(lastGeometry.ports).filter(
      (p) => p.section === sel.id,
    );
    if (ports.length) {
      const text = document.createElement("span");
      text.textContent = ["entry", "exit"]
        .map((role) => {
          const sides = ports
            .filter((p) => p.entry === (role === "entry"))
            .map((p) => p.side);
          return sides.length
            ? `${role === "entry" ? "Entry" : "Exit"}: ${sides.join(", ")}`
            : null;
        })
        .filter(Boolean)
        .join(" \u00b7 ");
      text.title =
        "Drag a port (the ringed diamond) to another edge to change its side";
      body.append(propRow("Ports", text));
    }
  } else if (sel.kind === "route") {
    body.append(
      idRow(
        `${entry.from} → ${entry.to} (${entry.line}), ${entry.points.length} points`,
      ),
    );
    const bundle = bundleOfRoute(sel.id);
    if (bundle)
      body.append(
        propRow(
          "Bundle lanes, left → right of travel (drag to reorder)",
          laneControl(bundle),
        ),
      );
  } else {
    if (sel.kind === "station" && entry.label_side) {
      const other = entry.label_side === "above" ? "below" : "above";
      body.append(
        actionControl(`Put label ${other}`, () =>
          sendGesture({ op: "label_side", station: sel.id, after: other }),
        ),
      );
    }
    body.append(
      propRow(
        "Position x, y",
        numberInputs([entry.x, entry.y], ([x, y]) =>
          sendGesture({
            op: KINDS[sel.kind].op,
            [sel.kind]: sel.id,
            after: [x, y],
          }),
        ),
      ),
    );
  }
  if (hasEdits(sel.kind, sel.id))
    body.append(
      actionControl("Reset to engine layout", () =>
        sendGesture(resetGestures(sel.kind, sel.id)),
      ),
    );
}

const LOGO_SIDES = [
  ["left", "Left"],
  ["top", "Top"],
  ["right", "Right"],
  ["bottom", "Bottom"],
];

const LOGO_PLACES = [
  ["title", "By the title"],
  ["tl", "Top left"],
  ["tr", "Top right"],
  ["bl", "Bottom left"],
  ["br", "Bottom right"],
  ["bottom", "Below the map"],
  ["right", "Right of the map"],
];

// The map's `%%metro logo_position:`, "legend" with none.
function logoPlacement() {
  return (readDirective("logo_position") || "legend").trim().toLowerCase();
}

function setLogoDirective(key, value) {
  setDirective(key, value);
  doRender();
}

// A value outside `options` (a pinned `br | canvas`, say) is listed as
// written, so the picker still shows what the map says.
function selectControl(options, value, onChange) {
  const select = document.createElement("select");
  const listed = options.some(([v]) => v === value)
    ? options
    : [[value, value], ...options];
  for (const [v, text] of listed)
    select.append(new Option(text, v, v === value, v === value));
  select.addEventListener("change", () => onChange(select.value));
  return select;
}

function checkControl(text, checked, onChange) {
  const label = document.createElement("label");
  label.className = "check";
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = checked;
  input.addEventListener("change", () => onChange(input.checked));
  label.append(input, ` ${text}`);
  return label;
}

function logoScaleRow(logo) {
  return propRow(
    "Logo scale (drag a corner handle to resize)",
    scaleInput(logo.scale, (after) =>
      sendGesture({ op: "logo_scale", logo: "logo", after }),
    ),
  );
}

function logoFileControls() {
  if (readDirective("logo") === null) {
    const add = actionControl("Add logo…", openLogo);
    add.id = "prop-logo-file";
    return [add];
  }
  const change = actionControl("Change logo…", openLogo);
  change.id = "prop-logo-file";
  return [change, actionControl("Remove logo", removeLogo)];
}

// A blank field leaves that side to fit the entries. A size too small for
// them grows to the least that holds them, which the note reports.
function legendSizeRows(legend) {
  const wrap = document.createElement("div");
  wrap.className = "prop-grid prop-grid-dense";
  const drawn = [legend.w, legend.h];
  const inputs = ["Legend width", "Legend height"].map((name, i) => {
    const input = document.createElement("input");
    input.type = "number";
    input.min = "1";
    input.step = "1";
    input.value = legend.size[i] === null ? "" : String(legend.size[i]);
    input.placeholder = String(Math.round(drawn[i]));
    input.setAttribute("aria-label", name);
    input.addEventListener("change", () =>
      sendGesture({
        op: "legend_size",
        legend: "legend",
        after: inputs.map((x) =>
          Number(x.value) > 0 ? Number(x.value) : null,
        ),
      }),
    );
    wrap.append(input);
    return input;
  });
  const rows = [propRow("Size w, h (blank fits the entries)", wrap)];
  if (legend.size.some((v, i) => v !== null && drawn[i] > v + 0.5)) {
    const note = document.createElement("div");
    note.className = "prop-empty";
    note.id = "prop-legend-grown";
    note.textContent = `Too small for the entries, so grown to ${Math.round(drawn[0])} × ${Math.round(drawn[1])}.`;
    rows.push(note);
  }
  return rows;
}

function positionRow(kind, x, y) {
  return propRow(
    "Position x, y",
    numberInputs([x, y], ([nx, ny]) =>
      sendGesture({ op: KINDS[kind].op, [kind]: kind, after: [nx, ny] }),
    ),
  );
}

function renderLegendProps(body, entry) {
  const logo = lastGeometry.logos && lastGeometry.logos.logo;
  const inLegend = Boolean(logo && logo.in_legend);
  if (readDirective("logo") !== null) {
    const included = logoPlacement() === "legend";
    body.append(
      checkControl("Include logo", included, (on) =>
        setLogoDirective("logo_position", on ? null : "title"),
      ),
    );
    if (included)
      body.append(
        propRow(
          "Logo side",
          selectControl(
            LOGO_SIDES,
            (readDirective("legend_logo") || "left").toLowerCase(),
            (v) => setLogoDirective("legend_logo", v === "left" ? null : v),
          ),
        ),
      );
  }
  body.append(
    propRow(
      "Entries",
      selectControl(
        [
          ["vertical", "Stacked"],
          ["horizontal", "In rows"],
        ],
        (readDirective("legend_layout") || "vertical").toLowerCase(),
        (v) => setLogoDirective("legend_layout", v === "vertical" ? null : v),
      ),
    ),
    propRow(
      "Align",
      selectControl(
        [
          ["auto", "Auto"],
          ["left", "Left"],
          ["right", "Right"],
          ["center", "Centre"],
          ["between", "Space between"],
          ["evenly", "Space evenly"],
        ],
        (readDirective("legend_align") || "auto").toLowerCase(),
        (v) => setLogoDirective("legend_align", v === "auto" ? null : v),
      ),
    ),
  );
  body.append(...legendSizeRows(entry));
  if (inLegend) body.append(logoScaleRow(logo));
  body.append(positionRow("legend", entry.x, entry.y), ...logoFileControls());
  const reset = [
    ...resetGestures("legend", "legend"),
    ...(inLegend ? resetGestures("logo", "logo").slice(1) : []),
  ];
  if (hasEdits("legend", "legend") || (inLegend && hasEdits("logo", "logo")))
    body.append(
      actionControl("Reset to engine layout", () => sendGesture(reset)),
    );
}

function renderLogoProps(body, entry) {
  const place = logoPlacement();
  body.append(
    propRow(
      "Place",
      selectControl(
        place === "legend"
          ? [["legend", "In the legend"], ...LOGO_PLACES]
          : LOGO_PLACES,
        place,
        (v) => setLogoDirective("logo_position", v === "legend" ? null : v),
      ),
    ),
    positionRow("logo", entry.x, entry.y),
    logoScaleRow(entry),
  );
  if (place !== "legend" && lastGeometry.legends && lastGeometry.legends.legend)
    body.append(
      actionControl("Put back in the legend", () =>
        setLogoDirective("logo_position", null),
      ),
    );
  body.append(...logoFileControls());
  if (hasEdits("logo", "logo"))
    body.append(
      actionControl("Reset to engine layout", () =>
        sendGesture(resetGestures("logo", "logo")),
      ),
    );
}

// The toolbar's Logo button: the panel of whatever holds the logo, or the
// file dialog when the map draws neither a legend nor a logo.
function openLogoPanel() {
  const logo = lastGeometry && lastGeometry.logos && lastGeometry.logos.logo;
  const target =
    logo && !logo.in_legend
      ? { kind: "logo", id: "logo" }
      : lastGeometry && lastGeometry.legends && lastGeometry.legends.legend
        ? { kind: "legend", id: "legend" }
        : null;
  if (!target) {
    openLogo();
    return;
  }
  if (editMode !== "free-edit") setMode("free-edit");
  setFreeSelection([target]);
}

function renderGroupProps(body) {
  const counts = {};
  freeSelected.forEach((s) => (counts[s.kind] = (counts[s.kind] || 0) + 1));
  body.append(
    idRow(
      Object.entries(counts)
        .map(([k, n]) => plural(n, k))
        .join(", "),
    ),
  );
  const nodes = freeSelected.filter((s) => NODE_KINDS.includes(s.kind));
  if (nodes.length > 1) {
    const align = (axis) => {
      const anchor = nodePosition(nodes[0].kind, nodes[0].id);
      sendGesture(
        nodes.map((s) => {
          const pos = nodePosition(s.kind, s.id);
          const after =
            axis === "y" ? [pos[0], anchor[1]] : [anchor[0], pos[1]];
          return { op: KINDS[s.kind].op, [s.kind]: s.id, after };
        }),
      );
    };
    body.append(
      actionControl("Align in a row", () => align("y")),
      actionControl("Align in a column", () => align("x")),
    );
  }
  const sections = freeSelected.filter((s) => s.kind === "section");
  if (sections.length)
    body.append(
      actionControl("Fit selected boxes to content", () =>
        sendGesture(
          sections.map((s) => ({ op: "fit_section", section: s.id })),
        ),
      ),
    );
  body.append(
    idRow("Drag any selected item or use the arrow keys to move them all."),
  );
  const edited = () => freeSelected.filter((s) => hasEdits(s.kind, s.id));
  if (edited().length)
    body.append(
      actionControl("Reset selection to engine layout", () =>
        sendGesture(edited().flatMap((s) => resetGestures(s.kind, s.id))),
      ),
    );
}

function numberInputs(values, onCommit) {
  const wrap = document.createElement("div");
  wrap.className = "prop-grid prop-grid-dense";
  const inputs = values.map((v) => {
    const input = document.createElement("input");
    input.type = "number";
    input.step = "1";
    input.value = String(v);
    // The panel is patched in place across renders, so the value to return to
    // is the one the field showed when editing began.
    let shown = input.value;
    input.addEventListener("focus", () => (shown = input.value));
    input.addEventListener("change", () => {
      if (input.value.trim() === "") input.value = shown;
      else onCommit(inputs.map((i) => Number(i.value)));
    });
    wrap.append(input);
    return input;
  });
  return wrap;
}

function scaleInput(value, onCommit) {
  const input = document.createElement("input");
  input.type = "number";
  input.min = "0.1";
  input.step = "0.1";
  input.value = String(value);
  input.addEventListener("change", () => {
    const v = Number(input.value);
    if (v > 0) onCommit(v);
  });
  return input;
}

function laneButton(text, title, onClick) {
  const button = document.createElement("button");
  button.textContent = text;
  button.title = title;
  button.addEventListener("click", onClick);
  return button;
}

function laneControl(bundle) {
  return orderList(
    bundle.lines,
    (after) => sendGesture({ op: "bundle_order", bundle: bundle.id, after }),
    { before: "left of travel", after: "right of travel", flip: true },
  );
}

// A reorderable list of line ids (drag a row, or use its arrows); `onOrder`
// receives the whole new order. Handlers read the order from the rows
// themselves, which the panel patch keeps current.
function orderList(order, onOrder, { before, after, flip, current } = {}) {
  const wrap = document.createElement("div");
  wrap.className = "lane-list";
  const rows = () => [...wrap.querySelectorAll(".lane-row")];
  const currentOrder = () => rows().map((r) => r.dataset.line);
  const move = (from, to) => {
    const next = currentOrder();
    if (from === to || to < 0 || to >= next.length) return;
    next.splice(to, 0, ...next.splice(from, 1));
    onOrder(next);
  };
  const step = (row, by) => {
    const from = rows().indexOf(row);
    laneFocus = {
      line: row.dataset.line,
      direction: by < 0 ? "up" : "down",
      from,
      list: wrap.closest("#prop-body, #line-order-list")?.id,
    };
    move(from, from + by);
  };
  let dragging = null;
  order.forEach((line, i) => {
    const row = document.createElement("div");
    row.className = "lane-row" + (line === current ? " current" : "");
    row.dataset.line = line;
    row.draggable = true;
    row.title = "Drag to move this line, or use the arrows";
    const grip = document.createElement("span");
    grip.className = "lane-grip";
    grip.textContent = "⠿";
    const swatch = document.createElement("i");
    swatch.className = "lane-swatch";
    const color = lineColor(line);
    if (color) swatch.style.background = color;
    const name = document.createElement("span");
    name.className = "lane-name";
    name.textContent = line;
    const up = laneButton("↑", `Move this line one place ${before}`, () =>
      step(row, -1),
    );
    up.dataset.direction = "up";
    up.disabled = i === 0;
    const down = laneButton("↓", `Move this line one place ${after}`, () =>
      step(row, 1),
    );
    down.dataset.direction = "down";
    down.disabled = i === order.length - 1;
    row.append(grip, swatch, name, up, down);
    row.addEventListener("dragstart", (e) => {
      dragging = rows().indexOf(row);
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", line);
      row.classList.add("dragging");
    });
    row.addEventListener("dragend", () => row.classList.remove("dragging"));
    row.addEventListener("dragover", (e) => {
      e.preventDefault();
      row.classList.add("drop-target");
    });
    row.addEventListener("dragleave", () =>
      row.classList.remove("drop-target"),
    );
    row.addEventListener("drop", (e) => {
      e.preventDefault();
      row.classList.remove("drop-target");
      if (dragging !== null) move(dragging, rows().indexOf(row));
    });
    wrap.append(row);
  });
  if (flip) {
    const footer = document.createElement("div");
    footer.className = "lane-flips";
    footer.append(
      laneButton("Flip", "Reverse the order", () =>
        onOrder(currentOrder().reverse()),
      ),
    );
    wrap.append(footer);
  }
  return wrap;
}

// The line a row's arrow button just moved, so focus can follow it to its
// new row once the reordered list is drawn.
let laneFocus = null;

function restoreLaneFocus(container) {
  if (!laneFocus || laneFocus.list !== container.id) return;
  const rows = [...container.querySelectorAll(".lane-row")];
  const row = rows.find((r) => r.dataset.line === laneFocus.line);
  if (!row || rows.indexOf(row) === laneFocus.from) return;
  const buttons = [...row.querySelectorAll("button[data-direction]")];
  const target =
    buttons.find(
      (b) => b.dataset.direction === laneFocus.direction && !b.disabled,
    ) || buttons.find((b) => !b.disabled);
  if (target && document.activeElement !== target) target.focus();
  laneFocus = null;
}

function lineDef(lineId) {
  return parseLineDefs().find((d) => d.id === lineId);
}

// The colour the preview paints, which a style's palette or the viewer's mode
// can make differ from the `%%metro line:` declaration.
function lineColor(lineId) {
  const drawn = el("preview").querySelector(
    "[data-route-id]" + selectorFor({ kind: "line", id: lineId }),
  );
  const stroke = drawn && getComputedStyle(drawn).stroke;
  if (stroke && stroke !== "none") return stroke;
  const def = lineDef(lineId);
  return def ? expandHex(def.light) : null;
}

/* --------------------------- edits document --------------------------- */

async function sha256Hex(text) {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(text),
  );
  return Array.from(new Uint8Array(digest), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}

// An edits file keeps sections, stations and ports whole as layout context,
// but only the routes and bundles the edits changed.
function documentGeometry(baseline, result) {
  const trimmed = [{ ...baseline }, { ...result }];
  ["routes", "bundles"].forEach((key) => {
    const before = baseline[key] || {};
    const after = result[key] || {};
    const changed = new Set(
      [...Object.keys(before), ...Object.keys(after)].filter(
        (k) => JSON.stringify(before[k]) !== JSON.stringify(after[k]),
      ),
    );
    const pick = (table) =>
      Object.fromEntries(Object.entries(table).filter(([k]) => changed.has(k)));
    trimmed[0][key] = pick(before);
    trimmed[1][key] = pick(after);
  });
  return trimmed;
}

async function editsDocument() {
  const source = editor.getValue();
  const opts = currentOptions();
  const [baseline, result] =
    lastBaseline && lastGeometry
      ? documentGeometry(lastBaseline, lastGeometry)
      : [{}, {}];
  return {
    format: EDITS_FORMAT,
    version: EDITS_VERSION,
    nf_metro_version: nfMetroVersion,
    source_sha256: await sha256Hex(source),
    source,
    render_options: {
      mode: opts.mode,
      layout_options: opts.layout_options,
    },
    comment: el("free-edit-comment").value.trim(),
    baseline,
    edits: freeEdits,
    result,
    files: Object.fromEntries(
      logoDirectivePaths()
        .filter((path) => logoFiles[path])
        .map((path) => [path, logoFiles[path]]),
    ),
  };
}

async function downloadEdits() {
  const doc = await editsDocument();
  downloadBlob(
    new Blob([JSON.stringify(doc, null, 2) + "\n"], {
      type: "application/json",
    }),
    mapSlug() + ".edits.json",
  );
}

function reportFromFreeEdit() {
  openReport();
  const comment = el("free-edit-comment").value.trim();
  el("report-text").value =
    (comment ? comment + "\n\n" : "") +
    "I fixed the layout by hand in the playground's free-edit mode. " +
    "The attached edits file shows where I wanted things.";
  el("report-submit").disabled = false;
}

// Free edit works on the drawing, so it hides the source when entered and
// puts it back as it was on leaving.
let sourceHiddenBeforeFreeEdit = null;

function syncSourceForFreeEdit(mode) {
  const hidden = el("split").classList.contains("source-hidden");
  if (mode === "free-edit" && sourceHiddenBeforeFreeEdit === null) {
    sourceHiddenBeforeFreeEdit = hidden;
    if (!hidden) setSourceHidden(true);
  } else if (mode !== "free-edit" && sourceHiddenBeforeFreeEdit !== null) {
    if (!sourceHiddenBeforeFreeEdit) setSourceHidden(false);
    sourceHiddenBeforeFreeEdit = null;
  }
}

function setSourceHidden(hidden) {
  el("split").classList.toggle("source-hidden", hidden);
  el("btn-show-source").classList.toggle("hidden", !hidden);
  if (!hidden) editor.refresh();
  drawOverlay();
}

/* ---------------------------- grid dragging --------------------------- */

const GRID_AXES = {
  x: { cell: "col", pos: "x", size: "w", span: "colspan" },
  y: { cell: "row", pos: "y", size: "h", span: "rowspan" },
};

// Each grid column spans the boxes of the sections whose cell starts in it;
// a column no section starts in sits between its neighbours at the mean
// column width. One spare column and row past the far edges take a section
// into new space.
function gridTracks(axis) {
  const a = GRID_AXES[axis];
  const tracks = new Map();
  Object.values(lastGeometry.sections).forEach((sec) => {
    const i = sec.grid[a.cell];
    if (i < 0) return;
    const lo = sec.bbox[a.pos];
    const hi = lo + sec.bbox[a.size] / Math.max(1, sec.grid[a.span]);
    const t = tracks.get(i);
    tracks.set(i, t ? [Math.min(t[0], lo), Math.max(t[1], hi)] : [lo, hi]);
  });
  if (!tracks.size) return [];
  const max = Math.max(...tracks.keys());
  const known = [...tracks.values()];
  const mean = known.reduce((sum, t) => sum + (t[1] - t[0]), 0) / known.length;
  const out = [];
  for (let i = 0; i <= max + 1; i++) {
    if (tracks.has(i))
      out.push({ i, lo: tracks.get(i)[0], hi: tracks.get(i)[1] });
    else {
      const prev = out.length ? out[out.length - 1].hi : 0;
      out.push({ i, lo: prev + 20, hi: prev + 20 + mean });
    }
  }
  return out;
}

function trackAt(tracks, v) {
  if (!tracks.length) return null;
  const gap = (t) =>
    v >= t.lo && v <= t.hi
      ? 0
      : Math.min(Math.abs(v - t.lo), Math.abs(v - t.hi));
  return tracks.reduce((best, t) => (gap(t) < gap(best) ? t : best));
}

function gridCellAt(tracks, p) {
  const col = trackAt(tracks.x, p.x);
  const row = trackAt(tracks.y, p.y);
  return col && row
    ? { col: col.i, row: row.i, colTrack: col, rowTrack: row }
    : null;
}

function spanAt(tracks, id, edge, p) {
  const grid = lastGeometry.sections[id].grid;
  const span = { rowspan: grid.rowspan, colspan: grid.colspan };
  const axis = edge === "e" ? "x" : "y";
  const a = GRID_AXES[axis];
  const track = trackAt(tracks[axis], p[axis]);
  if (track) span[a.span] = Math.max(1, track.i - grid[a.cell] + 1);
  return span;
}

function drawGridGhost(g, drag, p, s) {
  const { x: cols, y: rows } = drag.tracks;
  if (!cols.length || !rows.length) return;
  const top = rows[0].lo;
  const bottom = rows[rows.length - 1].hi;
  const left = cols[0].lo;
  const right = cols[cols.length - 1].hi;
  const outline = { class: "nfm-grid-track", "stroke-width": s / 4 };
  cols.forEach((c) =>
    svgEl(
      "rect",
      { x: c.lo, y: top, width: c.hi - c.lo, height: bottom - top, ...outline },
      g,
    ),
  );
  rows.forEach((r) =>
    svgEl(
      "rect",
      {
        x: left,
        y: r.lo,
        width: right - left,
        height: r.hi - r.lo,
        ...outline,
      },
      g,
    ),
  );
  let c0;
  let c1;
  let r0;
  let r1;
  if (drag.kind === "grid-move") {
    const cell = gridCellAt(drag.tracks, p);
    if (!cell) return;
    [c0, c1, r0, r1] = [
      cell.colTrack,
      cell.colTrack,
      cell.rowTrack,
      cell.rowTrack,
    ];
  } else {
    const grid = lastGeometry.sections[drag.id].grid;
    const span = spanAt(drag.tracks, drag.id, drag.edge, p);
    const at = (tracks, i) =>
      tracks.find((t) => t.i === i) || tracks[tracks.length - 1];
    c0 = at(cols, grid.col);
    c1 = at(cols, grid.col + span.colspan - 1);
    r0 = at(rows, grid.row);
    r1 = at(rows, grid.row + span.rowspan - 1);
  }
  svgEl(
    "rect",
    {
      x: c0.lo,
      y: r0.lo,
      width: c1.hi - c0.lo,
      height: r1.hi - r0.lo,
      class: "nfm-grid-target",
    },
    g,
  );
}

function drawSpanHandles(g, s, id) {
  const sec = lastGeometry.sections[id];
  if (!sec) return;
  sectionEdgeStrips(sec.bbox, s)
    .filter(([, , , , edge]) => edge === "e" || edge === "s")
    .forEach(([x, y, w, h, edge]) =>
      svgEl(
        "rect",
        {
          x,
          y,
          width: w,
          height: h,
          class: "nfm-h nfm-h-edge",
          "data-h": "span",
          "data-edge": edge,
          "data-id": id,
        },
        g,
      ),
    );
  sectionResizeHandles(sec.bbox)
    .filter(([, , edge]) => edge === "e" || edge === "s")
    .forEach(([x, y, edge]) =>
      squareHandle(g, x, y, s, {
        class: "nfm-h nfm-h-resize",
        "data-h": "span",
        "data-edge": edge,
        "data-id": id,
      }),
    );
}

const applyGridDrop = asOneEdit(function applyGridDrop(drop) {
  const cur = lastGeometry && lastGeometry.sections[drop.id]?.grid;
  if (!cur) return;
  if (drop.kind === "span") {
    if (drop.rowspan === cur.rowspan && drop.colspan === cur.colspan) return;
    setSectionGrid(drop.id, cur.col, cur.row, drop.rowspan, drop.colspan);
    return;
  }
  const { col, row } = drop.cell;
  if (col === cur.col && row === cur.row) return;
  const spot = { col, row, rowspan: cur.rowspan, colspan: cur.colspan };
  const shifted = insertedRows(drop.id, spot);
  if (shifted === null) {
    toast(
      "Another section spans that row, so there is no room to insert one there. Free edit can place it anywhere.",
    );
    return;
  }
  for (const [sid, g] of shifted)
    writeSectionGrid(sid, g.col, g.row + spot.rowspan, g.rowspan, g.colspan);
  setSectionGrid(drop.id, col, row, cur.rowspan, cur.colspan);
  gridDropCheck = editor.getValue();
});

function gridOverlap(a, b) {
  return (
    colsMeet(a, b) && a.row < b.row + b.rowspan && b.row < a.row + a.rowspan
  );
}

function colsMeet(a, b) {
  return a.col < b.col + b.colspan && b.col < a.col + a.colspan;
}

// The sections a drop at `spot` pushes down a row to make room: those it
// lands on, and every section at or below that row sharing columns with
// the drop or with one already pushed. An empty list when the cell is free;
// null when a section reaching down into the row from above blocks it.
function insertedRows(id, spot) {
  const others = Object.entries(lastGeometry.sections).filter(
    ([sid]) => sid !== id,
  );
  if (!others.some(([, s]) => gridOverlap(s.grid, spot))) return [];
  const pushed = new Map();
  const reach = [spot];
  while (reach.length) {
    const from = reach.pop();
    for (const [sid, s] of others) {
      if (pushed.has(sid) || !colsMeet(s.grid, from)) continue;
      if (s.grid.row >= spot.row) {
        pushed.set(sid, s.grid);
        reach.push(s.grid);
      } else if (s.grid.row + s.grid.rowspan > spot.row) {
        return null;
      }
    }
  }
  return [...pushed];
}

// The source a grid drop wrote, until its render reports: a drop the engine
// cannot lay out is undone rather than left as a broken map.
let gridDropCheck = null;

function settleGridDrop(res) {
  if (gridDropCheck === null || requestedSource !== gridDropCheck) return;
  gridDropCheck = null;
  if (res.ok) return;
  editor.undo();
  const reason = String(res.error || "")
    .replace(/^\w+Error:\s*/, "")
    .split(/[.:]\s/)[0];
  toast(
    `That arrangement can't be laid out (${reason}), so it was undone. Free edit can place a section anywhere.`,
  );
}

function dragSectionToCell(id, col, row) {
  applyGridDrop({ kind: "move", id, cell: { col, row } });
}

function setSectionSpan(id, rowspan, colspan) {
  applyGridDrop({ kind: "span", id, rowspan, colspan });
}

function wireFreeEdit() {
  const preview = el("preview");
  preview.addEventListener("pointerdown", onOverlayPointerDown);
  preview.addEventListener("pointermove", onOverlayPointerMove);
  preview.addEventListener("pointerup", onOverlayPointerUp);
  preview.addEventListener("pointercancel", cancelDrag);
  el("btn-free-undo").addEventListener("click", undoFreeEdit);
  el("btn-free-redo").addEventListener("click", redoFreeEdit);
  el("btn-free-reset").addEventListener("click", resetFreeEdits);
  el("btn-engine-view").addEventListener("click", () =>
    setEngineView(!engineView),
  );
  el("btn-fit-canvas").addEventListener("click", () =>
    sendGesture({ op: "fit_canvas", canvas: "canvas" }),
  );
  el("btn-fit-sections").addEventListener("click", () => {
    const ids = Object.keys(lastGeometry?.sections || {});
    if (ids.length)
      sendGesture(ids.map((id) => ({ op: "fit_section", section: id })));
  });
  el("btn-edits-download").addEventListener("click", downloadEdits);
  el("btn-edits-report").addEventListener("click", reportFromFreeEdit);
  el("btn-hide-source").addEventListener("click", () => setSourceHidden(true));
  el("btn-show-source").addEventListener("click", () => setSourceHidden(false));
  document.addEventListener("keydown", onFreeEditKey);
  updateFreeEditStatus();
}

/* ----------------------------- canvas text ----------------------------- */

// Free text boxes are `%%metro text:` lines. The line is their only record,
// so moving, resizing, typing and styling all rewrite it, in either mode.
const TEXT_LINE_RE =
  /^\s*%%metro\s+text:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\|\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)(?:\s*,\s*(\d+(?:\.\d+)?))?(?=\s|\|)([^|]*)\|(.*)$/;
// The renderer's limits (parser/model.py): beyond them it clamps or ignores.
const TEXT_MAX_COORD = 20000;
const TEXT_MAX_SIZE = 500;
const TEXT_ALIGNS = ["left", "center", "right"];
const TEXT_DEFAULT_WIDTH = 160;
const TEXT_MIN_WIDTH = 20;

let selectedText = null;
let placingText = false;
let textSession = null;
let inlineText = null;
let inlineTextPending = null;

// Whitespace-separated options; a space inside parentheses or after a comma
// stays within the option, as in the Python parser.
function splitTextOptions(text) {
  const options = [];
  let depth = 0;
  let current = "";
  for (const ch of text.replace(/,\s+/g, ",")) {
    if (ch === "(") depth++;
    else if (ch === ")") depth--;
    if (/\s/.test(ch) && depth <= 0) {
      if (current) options.push(current);
      current = "";
    } else current += ch;
  }
  if (current) options.push(current);
  return options;
}

function textIdOf(line) {
  return TEXT_LINE_RE.exec(line)?.[1];
}

function parseTextLine(line) {
  const m = line.match(TEXT_LINE_RE);
  if (!m) return null;
  const def = {
    id: m[1],
    x: Number(m[2]),
    y: Number(m[3]),
    w: m[4] ? Number(m[4]) : null,
    size: null,
    bold: false,
    italic: false,
    align: "left",
    color: null,
    dark: null,
    extra: [],
    text: m[6].trim().replace(/\\n/g, "\n"),
  };
  for (const option of splitTextOptions(m[5])) {
    const at = option.indexOf("=");
    const key = (at < 0 ? option : option.slice(0, at)).toLowerCase();
    const value = at < 0 ? "" : option.slice(at + 1);
    if ((key === "bold" || key === "italic") && !value) def[key] = true;
    else if (
      key === "size" &&
      Number(value) > 0 &&
      Number(value) <= TEXT_MAX_SIZE
    )
      def.size = Number(value);
    else if (key === "align" && TEXT_ALIGNS.includes(value.toLowerCase()))
      def.align = value.toLowerCase();
    else if (key === "color" && value) {
      [def.color, def.dark = null] = splitColorField(value);
    } else if (!["size", "align", "color"].includes(key))
      def.extra.push(option);
  }
  return def;
}

function formatTextLine(def) {
  const num = (v) => String(round2(v));
  const clamp = (v) => Math.min(Math.max(0, v), TEXT_MAX_COORD);
  const where = [def.x, def.y, ...(def.w ? [def.w] : [])]
    .map((v) => num(clamp(v)))
    .join(",");
  const options = [
    def.size ? `size=${num(def.size)}` : "",
    def.bold ? "bold" : "",
    def.italic ? "italic" : "",
    def.align !== "left" ? `align=${def.align}` : "",
    def.color ? `color=${def.color}${def.dark ? "," + def.dark : ""}` : "",
    ...def.extra,
  ].filter(Boolean);
  const text = def.text.replace(/\r?\n/g, "\\n");
  return `%%metro text: ${def.id} | ${[where, ...options].join(" ")} | ${text}`;
}

function textLineNo(id, lines = docLines()) {
  return lines.findLastIndex((line) => textIdOf(line) === id);
}

function textDef(id) {
  const line = lineOf(id);
  return line == null ? null : parseTextLine(line);
}

// Rewrites (or with `text` null removes) the text box's line; a new box goes
// after the directives at the top, before the graph.
function writeTextLine(id, text, origin) {
  const lines = docLines();
  const n = textLineNo(id, lines);
  if (n >= 0 && text === null) removeLines([n], origin);
  else if (n >= 0) replaceLine(n, text, origin);
  else if (text !== null) insertDirective(text, origin);
}

// A new directive goes after those at the top of the map, before the graph.
function insertDirective(text, origin) {
  const lines = docLines();
  const graph = lines.findIndex((l) => /^\s*(graph|flowchart)\b/.test(l));
  const header = lines.slice(0, graph < 0 ? lines.length : graph);
  const last = header.findLastIndex((l) => /^\s*%%metro\b/.test(l));
  insertLineAt(last + 1, text, origin);
}

// One undoable change to a text box, however many writes it takes (a typing
// burst, a colour drag): CodeMirror folds writes with one "*" origin into one
// step, and free edit records one entry on its own undo stack.
function beginTextChange(id) {
  if (textSession?.id !== id) {
    endTextChange();
    textSession = {
      id,
      before: lineOf(id),
      origin: foldingOrigin("text"),
    };
  }
  return textSession;
}

function endTextChange() {
  const session = textSession;
  textSession = null;
  if (!session || editMode !== "free-edit") return;
  const after = lineOf(session.id);
  if (after === session.before) return;
  pushCapped(editUndo, {
    text: { id: session.id, before: session.before, after },
  });
  editRedo = [];
  updateFreeEditStatus();
}

function lineOf(id) {
  const n = textLineNo(id);
  return n < 0 ? null : editor.getLine(n);
}

// Undoes (`side` "before") or redoes ("after") a free-edit text entry.
function replayTextChange(change, side) {
  // Skipped unless the line still matches the entry: the source was edited
  // since.
  const expected = change[side === "before" ? "after" : "before"];
  if (lineOf(change.id) === expected)
    writeTextLine(change.id, change[side], foldingOrigin("text-replay"));
  else toast("That text box changed in the source, so this step was skipped.");
  doRender();
  updateFreeEditStatus();
}

function updateText(id, patch, { ongoing = false } = {}) {
  const def = textDef(id);
  if (!def) return;
  const line = formatTextLine({ ...def, ...patch });
  if (line === lineOf(id)) return;
  const session = beginTextChange(id);
  writeTextLine(id, line, session.origin);
  if (!ongoing) endTextChange();
  doRender();
}

function addText(x, y, w) {
  const id = uniqueId("text");
  const session = beginTextChange(id);
  writeTextLine(
    id,
    formatTextLine({ id, x, y, w, align: "left", extra: [], text: "Text" }),
    session.origin,
  );
  endTextChange();
  setPlacingText(false);
  doRender();
  selectText(id);
  inlineTextPending = id;
}

function deleteText(id) {
  closeInlineText();
  const session = beginTextChange(id);
  writeTextLine(id, null, session.origin);
  endTextChange();
  selectText(null);
  doRender();
}

// The text box a pointer event landed on: its drawn glyphs, its outline once
// selected, or one of its resize handles. Unselected outlines pass clicks
// through to what lies beneath.
function textTarget(target) {
  if (editMode !== "select" && editMode !== "free-edit") return null;
  if (editMode === "free-edit" && engineView) return null;
  const handle = target.closest('[data-h="text"], [data-h="text-resize"]');
  if (handle)
    return {
      kind: handle.dataset.h,
      id: handle.dataset.id,
      edge: handle.dataset.edge,
    };
  const drawn = target.closest("[data-text-id]");
  return drawn ? { kind: "text", id: drawn.dataset.textId } : null;
}

function selectText(id) {
  selectedText = id;
  if (id) {
    selection = null;
    freeSelected = [];
    pendingSource = null;
  }
  highlightSelection();
  renderPropPanel();
}

function setPlacingText(on) {
  placingText = on;
  el("btn-add-text").setAttribute("aria-pressed", String(on));
  el("preview").classList.toggle("placing-text", on);
  setEditHint(
    on ? "Click the map to place a text box, or drag to set its width." : "",
  );
}

function textBox(id) {
  return lastGeometry?.texts?.[id] || null;
}

// The new box a drag (or a click, with the default width) places.
function placedBox(start, p) {
  const w = Math.abs(p.x - start.x);
  const dragged = w >= TEXT_MIN_WIDTH;
  return {
    x: Math.max(0, Math.round(dragged ? Math.min(start.x, p.x) : start.x)),
    y: Math.max(0, Math.round(start.y)),
    w: Math.round(dragged ? w : TEXT_DEFAULT_WIDTH),
  };
}

// What a text drag ends in, as the drag code's result: the box to write
// (`text`) and its ghost.
function textDragResult(drag, p) {
  const dx = p.x - drag.start.x;
  const dy = p.y - drag.start.y;
  if (drag.kind === "text-place") {
    const box = placedBox(drag.start, p);
    return { text: { add: true, ...box }, boxes: [{ ...box, h: 20 }] };
  }
  const b = textBox(drag.id);
  if (!b) return null;
  if (drag.kind === "text") {
    const x = Math.max(0, Math.round(b.x + dx));
    const y = Math.max(0, Math.round(b.y + dy));
    return { text: { id: drag.id, x, y }, boxes: [{ ...b, x, y }] };
  }
  let w = Math.round(
    Math.max(TEXT_MIN_WIDTH, drag.edge === "w" ? b.w - dx : b.w + dx),
  );
  if (drag.edge === "w") w = Math.min(w, Math.round(b.x + b.w));
  const x = drag.edge === "w" ? Math.round(b.x + b.w - w) : b.x;
  return { text: { id: drag.id, x, w }, boxes: [{ ...b, x, w }] };
}

function applyTextDrop(result) {
  if (result.add) addText(result.x, result.y, result.w);
  else {
    const { id, ...patch } = result;
    updateText(id, patch);
    selectText(id);
  }
}

function drawTextHandles(g, s) {
  Object.entries(lastGeometry.texts || {}).forEach(([id, b]) => {
    const selected = selectedText === id;
    svgEl(
      "rect",
      {
        x: b.x,
        y: b.y,
        width: b.w,
        height: b.h,
        class: "nfm-h nfm-h-text" + (selected ? " nfm-h-selected" : ""),
        "data-h": "text",
        "data-id": id,
      },
      g,
    );
    if (!selected) return;
    ["w", "e"].forEach((edge) =>
      squareHandle(g, edge === "w" ? b.x : b.x + b.w, b.y + b.h / 2, s, {
        class: "nfm-h nfm-h-resize",
        "data-h": "text-resize",
        "data-edge": edge,
        "data-id": id,
      }),
    );
  });
  if (inlineText) {
    previewSvg()
      ?.querySelector(`[data-text-id="${cssEsc(inlineText.id)}"]`)
      ?.setAttribute("visibility", "hidden");
  }
}

// Pushes typed text into the source, one undo step per burst. `commit` ends
// the burst; a box left empty is removed. Edits apply as they are typed, so
// closing the editor, Escape included, keeps what was typed and undo reverts it.
function textPusher(id) {
  const push = debounce(
    (text) => updateText(id, { text }, { ongoing: true }),
    300,
  );
  const commit = () => {
    push.flush();
    if (textDef(id)?.text === "") deleteText(id);
    else endTextChange();
  };
  return { push, commit };
}

function openInlineText(id) {
  closeInlineText();
  const svg = previewSvg();
  const box = textBox(id);
  const def = textDef(id);
  const ctm = svg?.getScreenCTM();
  if (!box || !def || !ctm) return;
  selectText(id);
  const shell = el("drop-target").getBoundingClientRect();
  const at = new DOMPoint(box.x, box.y).matrixTransform(ctm);
  const drawn = svg.querySelector(`[data-text-id="${cssEsc(id)}"]`);
  const style = drawn ? getComputedStyle(drawn) : null;
  const { push, commit } = textPusher(id);
  const { input, close } = openTextEditor({
    className: "nfm-inline-text",
    host: el("drop-target"),
    value: def.text,
    style: {
      left: `${at.x - shell.left}px`,
      top: `${at.y - shell.top}px`,
      width: `${Math.max(box.w, 60) * ctm.a + 4}px`,
      fontSize: `${box.size * ctm.a}px`,
      fontFamily: drawn?.getAttribute("font-family") || "inherit",
      fontWeight: def.bold ? "bold" : "normal",
      fontStyle: def.italic ? "italic" : "normal",
      textAlign: def.align,
      color: style?.fill || "inherit",
    },
    commitsOn: (k) => k.key === "Enter" && (k.metaKey || k.ctrlKey),
    onInput: push,
    onClose: () => {
      inlineText = null;
      commit();
      previewSvg()
        ?.querySelector(`[data-text-id="${cssEsc(id)}"]`)
        ?.removeAttribute("visibility");
    },
  });
  input.wrap = def.w ? "soft" : "off";
  input.setAttribute("aria-label", "Text");
  fitTextArea(input);
  inlineText = { id, close };
  drawOverlay();
}

function closeInlineText() {
  inlineText?.close(true);
}

// Opens the editor on a box just placed, once a render has drawn it.
function onTextRender() {
  if (inlineTextPending && textBox(inlineTextPending)) {
    const id = inlineTextPending;
    inlineTextPending = null;
    openInlineText(id);
  }
}

function hexOf(color) {
  if (!color) return null;
  const hex6 = expandHex(color);
  if (hex6) return hex6.toLowerCase();
  const probe = document.createElement("span");
  probe.style.color = color;
  document.body.append(probe);
  const resolved = rgbToHex(getComputedStyle(probe).color);
  probe.remove();
  return resolved;
}

function textColorControl(id, def, side) {
  const input = document.createElement("input");
  input.type = "color";
  const drawn = previewSvg()?.querySelector(`[data-text-id="${cssEsc(id)}"]`);
  const shown = side === "dark" ? def.dark || def.color : def.color;
  input.value =
    hexOf(shown) ||
    (drawn && rgbToHex(getComputedStyle(drawn).fill)) ||
    "#888888";
  input.title = side === "dark" ? "Colour in dark mode" : "Colour";
  if (side === "dark" && !def.color) {
    input.disabled = true;
    input.title = "Set a colour first; dark mode follows it until you pick one";
  }
  input.setAttribute("aria-label", input.title);
  wireColorInput(
    input,
    (value) => {
      const now = textDef(id);
      if (!now) return;
      const patch =
        side === "dark"
          ? { color: now.color || value, dark: value }
          : { color: value };
      updateText(id, patch, { ongoing: true });
    },
    endTextChange,
  );
  return input;
}

function numberField(value, placeholder, onCommit) {
  const input = numControl(value ?? "");
  input.placeholder = placeholder;
  input.addEventListener("change", () =>
    onCommit(input.value.trim() === "" ? null : Number(input.value)),
  );
  return input;
}

function renderTextProps(body, id) {
  const def = textDef(id);
  if (!def) return;
  body.append(idRow("id: " + id));

  const area = document.createElement("textarea");
  area.className = "prop-text";
  area.rows = 3;
  area.value = def.text;
  const { push, commit } = textPusher(id);
  area.addEventListener("input", () => push(area.value));
  area.addEventListener("blur", commit);
  body.append(propRow("Text", area));

  const box = textBox(id);
  const size = numberField(def.size, box ? String(box.size) : "", (v) =>
    updateText(id, { size: v > 0 ? Math.min(v, TEXT_MAX_SIZE) : null }),
  );
  size.min = "1";
  size.max = String(TEXT_MAX_SIZE);
  const width = numberField(def.w, "no wrap", (v) =>
    updateText(id, { w: v > 0 ? v : null }),
  );
  width.min = "0";
  const sizes = document.createElement("div");
  sizes.className = "prop-grid";
  sizes.append(size, width);
  body.append(propRow("Font size, wrap width", sizes));

  const styles = document.createElement("div");
  styles.className = "prop-grid prop-text-styles";
  [
    ["bold", "B", "Bold"],
    ["italic", "I", "Italic"],
  ].forEach(([key, text, title]) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `prop-toggle prop-${key}`;
    button.textContent = text;
    button.title = title;
    button.setAttribute("aria-label", title);
    button.setAttribute("aria-pressed", String(def[key]));
    button.addEventListener("click", () =>
      updateText(id, { [key]: !textDef(id)?.[key] }),
    );
    styles.append(button);
  });
  const align = document.createElement("select");
  align.title = "Alignment";
  align.setAttribute("aria-label", "Alignment");
  TEXT_ALIGNS.forEach((value) => {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = value;
    opt.selected = def.align === value;
    align.append(opt);
  });
  align.addEventListener("change", () =>
    updateText(id, { align: align.value }),
  );
  styles.append(align);
  body.append(propRow("Style", styles));

  const colors = document.createElement("div");
  colors.className = "prop-grid prop-text-colors";
  colors.append(
    textColorControl(id, def, "light"),
    textColorControl(id, def, "dark"),
  );
  const reset = document.createElement("button");
  reset.type = "button";
  reset.textContent = "Theme colour";
  reset.hidden = !def.color;
  reset.addEventListener("click", () =>
    updateText(id, { color: null, dark: null }),
  );
  colors.append(reset);
  body.append(propRow("Colour (light, dark)", colors));

  body.append(
    propRow(
      "Position x, y",
      numberInputs([def.x, def.y], ([x, y]) => updateText(id, { x, y })),
    ),
  );

  body.append(deleteControl("Delete text", () => deleteText(id)));
}

function onTextKey(e) {
  if (!selectedText || isTypingTarget(e.target)) return;
  if (e.target.closest("button, [role='button']")) return;
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === "Delete" || e.key === "Backspace") {
    e.preventDefault();
    deleteText(selectedText);
    return;
  }
  if (e.key === "Enter") {
    e.preventDefault();
    openInlineText(selectedText);
    return;
  }
  const dir = {
    ArrowLeft: [-1, 0],
    ArrowRight: [1, 0],
    ArrowUp: [0, -1],
    ArrowDown: [0, 1],
  }[e.key];
  const def = dir && textDef(selectedText);
  if (!def) return;
  e.preventDefault();
  const step = e.shiftKey ? 10 : 1;
  updateText(selectedText, {
    x: def.x + dir[0] * step,
    y: def.y + dir[1] * step,
  });
}

function wireCanvasText() {
  el("btn-add-text").addEventListener("click", () =>
    setPlacingText(!placingText),
  );
  el("preview").addEventListener("scroll", closeInlineText);
  document.addEventListener("keydown", onTextKey);
}

/* -------------------------------- export ------------------------------- */

function downloadBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// The preview SVG carries no color-scheme (it inherits the preview pane's), so a
// standalone export needs the chosen render mode baked onto the root for
// light-dark() to resolve to it wherever the file is opened or rasterized.
function pinColorScheme(svg, mode) {
  if (/<svg[^>]*\bcolor-scheme/.test(svg)) return svg;
  return svg.replace(/<svg\s/, `<svg style="color-scheme: ${mode}" `);
}

function exportSvg() {
  if (!lastSvg) return;
  const svg = pinColorScheme(lastSvg, modeFromSource());
  downloadBlob(new Blob([svg], { type: "image/svg+xml" }), "metro_map.svg");
  markExportComplete();
}

function svgWithIntrinsicSize(svg) {
  // A responsive SVG carries only a viewBox; canvas rasterization needs an
  // intrinsic width/height, so derive them from the viewBox.
  const m = svg.match(/viewBox="([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)"/);
  const w = m ? parseFloat(m[3]) : 1200;
  const h = m ? parseFloat(m[4]) : 800;
  const sized = /<svg[^>]*\swidth=/.test(svg)
    ? svg
    : svg.replace(/<svg\s/, `<svg width="${w}" height="${h}" `);
  return { svg: sized, w, h };
}

async function exportPng() {
  if (!lastSvg) return;
  const scale = 2;
  const pinned = pinColorScheme(lastSvg, modeFromSource());
  const { svg, w, h } = svgWithIntrinsicSize(pinned);
  const url = URL.createObjectURL(
    new Blob([svg], { type: "image/svg+xml;charset=utf-8" }),
  );
  try {
    const img = new Image();
    await new Promise((resolve, reject) => {
      img.onload = resolve;
      img.onerror = () => reject(new Error("rasterization failed"));
      img.src = url;
    });
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(w * scale));
    canvas.height = Math.max(1, Math.round(h * scale));
    const ctx = canvas.getContext("2d");
    ctx.scale(scale, scale);
    ctx.drawImage(img, 0, 0);
    const blob = await new Promise((resolve) =>
      canvas.toBlob(resolve, "image/png"),
    );
    if (!blob) throw new Error("canvas produced no image");
    downloadBlob(blob, "metro_map.png");
    markExportComplete();
  } catch (err) {
    toast("PNG export failed: " + err.message);
  } finally {
    URL.revokeObjectURL(url);
  }
}

function mapSlug(source = editor.getValue()) {
  return (
    mapTitle(source)
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "") || "metro-map"
  );
}

async function exportSourceFile(options) {
  const source = editor.getValue();
  downloadBlob(
    new Blob([await sourceWithEdits(source, options)], { type: "text/plain" }),
    `${mapSlug(source)}.mmd`,
  );
  saveDraft();
  markExportComplete();
}

function markExportComplete() {
  el("route-export").classList.add("complete");
}

/* ------------------------------- sharing ------------------------------- */

function _bytesToB64url(arr) {
  let bin = "";
  arr.forEach((b) => (bin += String.fromCharCode(b)));
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function _b64urlToBytes(b64) {
  const pad = b64.length % 4 ? "=".repeat(4 - (b64.length % 4)) : "";
  const bin = atob(b64.replace(/-/g, "+").replace(/_/g, "/") + pad);
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

// A link's map is read with a cap on its size, so a crafted link cannot make
// the page decompress gigabytes.
const MAX_LINK_BYTES = 4 * 1024 * 1024;

class LinkTooLarge extends Error {}

const strictUtf8 = new TextDecoder("utf-8", { fatal: true });

function b64urlDecode(b64) {
  if ((b64.length * 3) / 4 > MAX_LINK_BYTES) throw new LinkTooLarge();
  return strictUtf8.decode(_b64urlToBytes(b64));
}

async function b64urlEncodeGz(str) {
  const cs = new CompressionStream("gzip");
  const writer = cs.writable.getWriter();
  writer.write(new TextEncoder().encode(str));
  writer.close();
  return _bytesToB64url(
    new Uint8Array(await new Response(cs.readable).arrayBuffer()),
  );
}

async function b64urlDecodeGz(b64) {
  const ds = new DecompressionStream("gzip");
  const writer = ds.writable.getWriter();
  writer.write(_b64urlToBytes(b64)).catch(() => {});
  writer.close().catch(() => {});
  const reader = ds.readable.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.length;
    if (size > MAX_LINK_BYTES) {
      reader.cancel().catch(() => {});
      throw new LinkTooLarge();
    }
    chunks.push(value);
  }
  return strictUtf8.decode(await new Blob(chunks).arrayBuffer());
}

// The map a link's hash carries, or null when it carries none. Throws when
// the map is there but cannot be decoded; unreadable hand edits only flag
// `editsUnreadable`, since the map itself still opens.
async function readHashMap() {
  const params = new URLSearchParams(location.hash.slice(1));
  const gz = params.get("mmd-gz");
  const plain = params.get("mmd");
  if (!gz && !plain) return null;
  const source = gz ? await b64urlDecodeGz(gz) : b64urlDecode(plain);
  const map = {
    source,
    edits: [],
    editsUnreadable: false,
    logoSizes: decodeLogoSizes(params.get("logos")),
  };
  const edits = params.get("edits-gz");
  if (edits) {
    try {
      const parsed = JSON.parse(await b64urlDecodeGz(edits));
      if (!Array.isArray(parsed)) throw new Error("not a changeset");
      map.edits = parsed;
    } catch (_) {
      map.editsUnreadable = true;
    }
  }
  return map;
}

// A link made in free edit opens in free edit (`?mode=free-edit`).
function _pageUrl(hash) {
  const params = new URLSearchParams(location.search);
  if (editMode === "free-edit") params.set("mode", "free-edit");
  else params.delete("mode");
  const search = params.toString();
  return (
    location.origin + location.pathname + (search ? "?" + search : "") + hash
  );
}

async function compressedShareUrl(source = editor.getValue()) {
  const params = new URLSearchParams({
    "mmd-gz": await b64urlEncodeGz(source),
  });
  const edits = await savedEdits();
  if (edits.length)
    params.set("edits-gz", await b64urlEncodeGz(JSON.stringify(edits)));
  const sizes = encodeLogoSizes(await mapLogoSizes());
  if (sizes) params.set("logos", sizes);
  return _pageUrl(`#${params}`);
}

// Logos uploaded for a repo path stay in this browser; a link carries only
// the path, so the recipient sees a placeholder.
function logoShareNote() {
  return logoDirectivePaths().some((p) => logoFiles[p])
    ? ". Uploaded logos are not in links (recipients see a same-size placeholder); Save → Hand edits report keeps them."
    : "";
}

async function shareLink() {
  const url = await compressedShareUrl();
  history.replaceState(null, "", url);
  markExportComplete();
  try {
    await navigator.clipboard.writeText(url);
    toast("Share link copied to clipboard" + logoShareNote());
  } catch (_) {
    toast("Share link is in the address bar" + logoShareNote());
  }
}

// The clipboard item takes the text as a promise because encoding the edits
// is async, and Safari only allows a clipboard write inside the click itself.
async function copySource() {
  const text = sourceWithEdits(editor.getValue());
  const copied = freeEdits.length
    ? "Source and hand edits copied to clipboard"
    : "Source copied to clipboard";
  try {
    const blob = text.then((t) => new Blob([t], { type: "text/plain" }));
    await navigator.clipboard.write([
      new ClipboardItem({ "text/plain": blob }),
    ]);
    toast(copied);
  } catch (_) {
    try {
      await navigator.clipboard.writeText(await text);
      toast(copied);
    } catch (_) {
      toast("Copy failed — select all in the editor and copy manually");
    }
  }
}

/* ----------------------------- bug report ----------------------------- */

const MAX_ISSUE_URL_LENGTH = 7500;
const MAX_ISSUE_SOURCE_LENGTH = 6000;
const MAX_ISSUE_EXPLANATION_LENGTH = 3000;

function issueSourceBlock(mmd, limit, hasReproduceLink) {
  if (mmd.length <= limit) return mmd;
  const location = hasReproduceLink
    ? "full map in the reproduce link"
    : "attach the full .mmd file to this issue";
  return mmd.slice(0, limit) + `\n... (truncated; ${location})`;
}

function issueExplanationBlock(explanation, limit) {
  if (explanation.length <= limit) return explanation;
  return (
    explanation.slice(0, limit) +
    "\n... (truncated; add the remaining details after opening this issue)"
  );
}

function issueUrl(explanation, opts, mmd, sourceLimit, reproduceUrl) {
  const mmdBlock = issueSourceBlock(mmd, sourceLimit, Boolean(reproduceUrl));
  const reproduce = reproduceUrl
    ? `[Open this map in the playground](${reproduceUrl})`
    : "The map is too large for a reproduce link. Attach the `.mmd` file to this issue.";
  const body = `## What's wrong

${explanation}

## Map source

\`\`\`
${mmdBlock}
\`\`\`

## Reproduce

${reproduce}
${
  freeEdits.length
    ? `
The reporter hand-edited ${freeEdits.length} part(s) of the layout in free-edit mode; the reproduce link carries those edits. Attach the downloaded \`.edits.json\` file for the full before/after geometry.
`
    : ""
}
## Environment

- nf-metro: ${nfMetroVersion || "unknown"}
- build: ${buildSha || "unknown"}
- theme: ${themeDirectiveValue() || "default"}
- debug: ${opts.debug}
- page: ${location.href.split("#")[0]}
- user agent: ${navigator.userAgent}
`;
  const firstLine = explanation.trim().split("\n")[0].slice(0, 70);
  const params = new URLSearchParams({
    title: `[playground] ${firstLine}`,
    body,
    labels: "playground",
  });
  return `https://github.com/${REPO}/issues/new?${params.toString()}`;
}

function fitIssueUrl(explanation, opts, mmd, reproduceUrl) {
  let low = 0;
  let high = Math.min(mmd.length, MAX_ISSUE_SOURCE_LENGTH);
  let best = issueUrl(explanation, opts, mmd, 0, reproduceUrl);
  if (best.length > MAX_ISSUE_URL_LENGTH) return null;
  const fullest = issueUrl(explanation, opts, mmd, high, reproduceUrl);
  if (fullest.length <= MAX_ISSUE_URL_LENGTH) return fullest;
  if (high === mmd.length) high -= 1;

  while (low <= high) {
    const limit = Math.floor((low + high) / 2);
    const candidate = issueUrl(explanation, opts, mmd, limit, reproduceUrl);
    if (candidate.length <= MAX_ISSUE_URL_LENGTH) {
      best = candidate;
      low = limit + 1;
    } else {
      high = limit - 1;
    }
  }
  return best;
}

function fitIssueExplanation(explanation, opts, mmd) {
  let low = 0;
  let high = Math.min(explanation.length, MAX_ISSUE_EXPLANATION_LENGTH);
  let best = issueUrl(
    issueExplanationBlock(explanation, 0),
    opts,
    mmd,
    0,
    null,
  );

  while (low <= high) {
    const limit = Math.floor((low + high) / 2);
    const candidate = issueUrl(
      issueExplanationBlock(explanation, limit),
      opts,
      mmd,
      0,
      null,
    );
    if (candidate.length <= MAX_ISSUE_URL_LENGTH) {
      best = candidate;
      low = limit + 1;
    } else {
      high = limit - 1;
    }
  }
  return best;
}

async function buildIssueUrl(explanation) {
  const opts = currentOptions();
  const mmd = editor.getValue();
  const issueExplanation = issueExplanationBlock(
    explanation,
    MAX_ISSUE_EXPLANATION_LENGTH,
  );
  const reproduceUrl = await compressedShareUrl(mmd);
  const withReproduce =
    reproduceUrl.length < MAX_ISSUE_URL_LENGTH
      ? fitIssueUrl(issueExplanation, opts, mmd, reproduceUrl)
      : null;
  return (
    withReproduce ||
    fitIssueUrl(issueExplanation, opts, mmd, null) ||
    fitIssueExplanation(explanation, opts, mmd)
  );
}

function openReport() {
  el("report-text").value = "";
  el("report-submit").disabled = true;
  openDialog("report-modal", "report-text");
}

function closeReport() {
  closeDialog("report-modal");
}

async function submitReport() {
  const explanation = el("report-text").value.trim();
  if (!explanation) {
    el("report-text").focus();
    return;
  }
  const reportWindow = window.open("about:blank", "_blank");
  if (reportWindow) reportWindow.opener = null;
  closeReport();
  const url = await buildIssueUrl(explanation);
  // Exposed so the e2e suite can assert the prefilled issue without
  // navigating to github.com.
  window.__nfMetroLastIssueUrl = url;
  if (reportWindow) reportWindow.location.href = url;
}

/* -------------------------- nextflow import --------------------------- */

function openConvert() {
  el("convert-text").value = SAMPLE_NEXTFLOW_DAG;
  el("convert-error").classList.add("hidden");
  openDialog("convert-modal", "convert-text");
}

function closeConvert() {
  closeDialog("convert-modal");
}

async function submitConvert() {
  const dag = el("convert-text").value;
  if (!dag.trim() || !workerReady) return;
  el("convert-submit").disabled = true;
  el("convert-submit").textContent = "Converting…";
  let res;
  const asked = documentGeneration;
  try {
    res = await workerCall("convert", { source: dag });
  } catch (err) {
    res = { ok: false, error: String(err) };
  } finally {
    el("convert-submit").disabled = false;
    el("convert-submit").textContent = "Convert";
  }
  if (asked !== documentGeneration) return;
  if (!res.ok) {
    const box = el("convert-error");
    box.textContent = "Conversion failed: " + res.error;
    box.classList.remove("hidden");
    return;
  }
  discardFreeEdits();
  editor.setValue(res.mmd);
}

/* ----------------------------- logo upload ------------------------------ */

// The playground runs in the browser, with no access to the user's disk, so a
// logo comes in one of two ways. With a repo path, the directive keeps that
// path (as the map's repo needs it) and the uploaded image is placed at it
// inside the worker's sandbox, so the preview and exports show the real
// logo; a path with no upload renders a placeholder. Without a path, the
// image is embedded in the directive as a data: URI and travels with the
// source.
const LOGO_DATA_URI_WARN_LENGTH = 70_000; // ~50KB of image data, base64-inflated

// The data URIs chosen in the logo modal, light then dark.
const pendingLogo = { light: null, dark: null };

function readFileAsDataUri(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () =>
      reject(reader.error || new Error("file read failed"));
    reader.readAsDataURL(file);
  });
}

function logoDirectivePaths() {
  return (readDirective("logo") || "")
    .split("|")
    .map((p) => p.trim())
    .filter((p) => p && !p.startsWith("data:"));
}

function openLogo() {
  const [light = "", dark = ""] = logoDirectivePaths();
  for (const variant of ["", "-dark"]) {
    el(`logo-file${variant}`).value = "";
    el(`logo-preview${variant}`).src = "";
    el(`logo-preview${variant}`).classList.add("hidden");
  }
  el("logo-path").value = light;
  el("logo-path-dark").value = dark;
  el("logo-warn").classList.add("hidden");
  el("logo-error").classList.add("hidden");
  pendingLogo.light = null;
  pendingLogo.dark = null;
  updateLogoSubmit();
  openDialog("logo-modal", "logo-file");
}

function closeLogo() {
  closeDialog("logo-modal");
}

function updateLogoSubmit() {
  const path = el("logo-path").value.trim();
  el("logo-submit").disabled = !(pendingLogo.light || path);
  const embedding = !path && pendingLogo.light;
  el("logo-warn").classList.toggle(
    "hidden",
    !embedding || pendingLogo.light.length <= LOGO_DATA_URI_WARN_LENGTH,
  );
}

function logoError(message) {
  el("logo-error").textContent = message;
  el("logo-error").classList.remove("hidden");
}

async function handleLogoFile(file, variant) {
  el("logo-error").classList.add("hidden");
  if (!file) return;
  let uri;
  try {
    uri = await readFileAsDataUri(file);
  } catch (err) {
    logoError("Could not read that file: " + err);
    return;
  }
  // Drop once the renderer reads SVG logos (seqeralabs/nf-metro#2251).
  if (!LOGO_URI.test(uri)) {
    logoError(
      "Use a PNG, JPEG, GIF or WebP image; nf-metro cannot read SVG logos.",
    );
    return;
  }
  const suffix = variant === "dark" ? "-dark" : "";
  el(`logo-preview${suffix}`).src = uri;
  el(`logo-preview${suffix}`).classList.remove("hidden");
  pendingLogo[variant] = uri;
  updateLogoSubmit();
}

function submitLogo() {
  const path = el("logo-path").value.trim();
  const darkPath = el("logo-path-dark").value.trim();
  let value;
  if (path) {
    const next = { ...logoFiles };
    if (pendingLogo.light) next[path] = pendingLogo.light;
    if (darkPath && pendingLogo.dark) next[darkPath] = pendingLogo.dark;
    setLogoFiles(next);
    for (const uploaded of Object.keys(next)) delete logoSizes[uploaded];
    value = darkPath ? `${path} | ${darkPath}` : path;
  } else if (pendingLogo.light) {
    value = pendingLogo.dark
      ? `${pendingLogo.light} | ${pendingLogo.dark}`
      : pendingLogo.light;
  } else {
    return;
  }
  setDirective("logo", value);
  closeLogo();
  saveDraft();
  doRender();
}

function removeLogo() {
  const next = { ...logoFiles };
  for (const path of logoDirectivePaths()) {
    delete next[path];
    delete logoSizes[path];
  }
  setLogoFiles(next);
  setDirective("logo", null);
  closeLogo();
  saveDraft();
  doRender();
}

// An absolute or URL logo path the sandbox cannot resolve still fails the
// render; point at the fix rather than leaving the raw parser error.
function friendlyRenderError(msg) {
  if (/%%metro logo:.*not found/.test(msg)) {
    return (
      msg +
      "\n\nThe playground can't read logo files from disk - use the Logo button and Change logo… to upload the image for that path, or give a path relative to the map."
    );
  }
  return msg;
}

/* -------------------------------- utils -------------------------------- */

// Cancels each throttled call waiting its turn.
const waitingThrottles = new Set();

function throttle(fn, ms) {
  let last = 0;
  let timer = null;
  const cancel = () => {
    clearTimeout(timer);
    timer = null;
    waitingThrottles.delete(cancel);
  };
  const run = () => {
    cancel();
    last = Date.now();
    fn();
  };
  const throttled = () => {
    if (timer) return;
    const wait = last + ms - Date.now();
    if (wait <= 0) run();
    else {
      timer = setTimeout(run, wait);
      waitingThrottles.add(cancel);
    }
  };
  throttled.flush = () => {
    if (timer) run();
  };
  return throttled;
}

function debounce(fn, ms) {
  let t = null;
  let pending = null;
  const run = () => {
    clearTimeout(t);
    t = null;
    const args = pending;
    pending = null;
    fn(...args);
  };
  const debounced = (...args) => {
    pending = args;
    clearTimeout(t);
    t = setTimeout(run, ms);
  };
  debounced.flush = () => {
    if (t !== null) run();
  };
  return debounced;
}

let toastTimer;
function toast(msg) {
  const t = el("toast");
  t.textContent = msg;
  t.classList.remove("is-hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    t.classList.add("is-hidden");
    toastTimer = setTimeout(() => (t.textContent = ""), 200);
  }, 2400);
}

/* ------------------------------ examples ------------------------------ */

async function loadExamples() {
  let groups;
  try {
    const resp = await fetch("examples.json", { cache: "no-store" });
    if (!resp.ok) return;
    groups = await resp.json();
  } catch (_) {
    return; // no manifest shipped; the starter remains available
  }
  const select = el("example-select");
  const available = new Map(
    groups
      .flatMap(({ entries }) => entries)
      .map((entry) => [entry.name, entry.mmd]),
  );
  const curated = [
    ["Start here", ["simple_pipeline", "rnaseq_auto", "rnaseq_sections"]],
    [
      "Pipeline shapes",
      [
        "fanout_bundle_plus_spurs",
        "folded_corridor_distinct_lanes",
        "cross_track_interchange",
      ],
    ],
    [
      "Presentation",
      ["directional_flow", "line_spread", "marker_styles", "file_icons"],
    ],
  ];
  curated.forEach(([label, names]) => {
    const optgroup = document.createElement("optgroup");
    optgroup.label = label;
    names.forEach((name) => {
      const mmd = available.get(name);
      if (mmd == null) return;
      examples[name] = mmd;
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name
        .replaceAll("_", " ")
        .replace(/\b\w/g, (letter) => letter.toUpperCase());
      optgroup.append(opt);
    });
    if (optgroup.children.length) select.append(optgroup);
  });
}

/* ----------------------------- build info ------------------------------ */

// Generated by the docs deploy workflow (no equivalent in local dev, where the
// fetch 404s and the hint just stays hidden) so a deployed build can be traced
// back to the exact nf-metro commit it was published from.
async function loadBuildInfo() {
  let sha;
  try {
    const resp = await fetch("build-info.json", { cache: "no-store" });
    if (!resp.ok) return;
    ({ sha } = await resp.json());
  } catch (_) {
    return;
  }
  if (!sha) return;
  buildSha = sha;
  const hint = el("build-hint");
  if (!hint) return;
  const short = sha.slice(0, 7);
  hint.textContent = short;
  hint.href = `https://github.com/${REPO}/commit/${sha}`;
  hint.title = `Playground build ${short} — view commit on GitHub`;
  hint.classList.remove("hidden");
}

function loadExample(value) {
  if (!value) return;
  const mmd = value === "__seed__" ? SEED : examples[value];
  if (mmd != null) replaceDocument(mmd, "Loaded example");
  // The dropdown is an action menu, not a state mirror: reset to the
  // placeholder so re-picking the same entry fires `change` again.
  el("example-select").value = "";
}

function closeWelcome() {
  closeDialog("welcome-modal");
}

function markWelcomeSeen() {
  try {
    storage.setItem(WELCOME_KEY, "seen");
  } catch (_) {}
}

function showWelcomeIfNeeded() {
  if (EMBED || new URLSearchParams(location.search).has("skip-welcome")) return;
  let seen = false;
  try {
    seen = storage.getItem(WELCOME_KEY) === "seen";
  } catch (_) {}
  if (!seen && !location.hash) {
    const draft = storedJson(DRAFT_KEY, null);
    el("welcome-continue").classList.toggle(
      "hidden",
      !draft?.source || draft.source === SEED,
    );
    openDialog("welcome-modal", "welcome-import");
  }
}

// The map's own settings share the side panel with the selection: they show
// whenever the panel is open and nothing is selected.
const MAP_SETTINGS_KEY = "nf-metro-playground-map-settings";
let mapSettingsOpen = storedJson(MAP_SETTINGS_KEY, false) === true;

function setMapSettingsOpen(open, { layout = false } = {}) {
  mapSettingsOpen = open;
  try {
    storage.setItem(MAP_SETTINGS_KEY, JSON.stringify(open));
  } catch (_) {
    // Per-viewer convenience only.
  }
  if (layout) el("advanced").open = true;
  if (open) {
    if (editMode === "free-edit") setFreeSelection([]);
    else clearSelection();
  }
  el("btn-map-settings").setAttribute("aria-pressed", String(open));
  renderPropPanel();
}

function showMobileView(view) {
  if (EMBED) view = "preview";
  document.querySelectorAll(".mobile-view").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  el("split").dataset.mobileView = view;
  if (view === "source") setTimeout(() => editor.refresh(), 0);
}

function wireFileDrop() {
  const target = el("drop-target");
  ["dragenter", "dragover"].forEach((type) =>
    target.addEventListener(type, (event) => {
      event.preventDefault();
      el("drop-invitation").classList.remove("hidden");
    }),
  );
  ["dragleave", "drop"].forEach((type) =>
    target.addEventListener(type, (event) => {
      event.preventDefault();
      el("drop-invitation").classList.add("hidden");
    }),
  );
  target.addEventListener("drop", (event) =>
    openSourceFile(event.dataTransfer.files[0]),
  );
}

// Modal dialogs are native <dialog>s: showModal() makes the rest of the page
// inert and keeps focus inside, and Escape closes them. Focus goes back to
// what had it before the dialog opened (or before the dialog that opened
// this one).
const dialogReturnFocus = new Map();

// Where focus returns for a dialog opened by a palette action, which runs
// after the palette has closed.
let paletteReturnFocus = null;

function openDialog(id, focusId) {
  const dialog = el(id);
  if (!dialog.open) {
    let back = paletteReturnFocus || document.activeElement;
    const host = back?.closest("dialog");
    if (host && dialogReturnFocus.has(host)) back = dialogReturnFocus.get(host);
    dialogReturnFocus.set(dialog, back);
    dialog.showModal();
  }
  if (focusId) el(focusId).focus();
}

function closeDialog(id) {
  const dialog = el(id);
  if (dialog.open) dialog.close();
}

function wireDialogs() {
  document.querySelectorAll("dialog.modal-dialog").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });
    // Focus goes back only if the dialog's action left it unclaimed.
    dialog.addEventListener("close", () => {
      const back = dialogReturnFocus.get(dialog);
      dialogReturnFocus.delete(dialog);
      const active = document.activeElement;
      const unclaimed =
        active === document.body || active === back || dialog.contains(active);
      if (
        back?.isConnected &&
        unclaimed &&
        !document.querySelector("dialog[open]")
      )
        back.focus();
    });
  });
  el("welcome-modal").addEventListener("close", markWelcomeSeen);
}

let commandSelection = 0;
// The actions, built once each time the palette opens.
let commandList = [];

function commandActions() {
  return [
    ["Import a Nextflow DAG", "Document", openConvert],
    ["Open a map or edits file", "Document", () => el("file-open").click()],
    ["Start a new map", "Document", newDocument],
    [
      "Show source completions",
      "Source",
      () => {
        closeCommands();
        editor.focus();
        showSourceCompletions();
      },
    ],
    ["Insert a section block", "Source", () => insertSnippet("btn-section")],
    ["Insert a line", "Source", () => insertSnippet("btn-line")],
    ["Insert an edge", "Source", () => insertSnippet("btn-edge")],
    ["Undo source edit", "Source", () => editor.undo()],
    ["Redo source edit", "Source", () => editor.redo()],
    ["Open map settings", "Preview", () => setMapSettingsOpen(true)],
    [
      "Open layout settings",
      "Preview",
      () => setMapSettingsOpen(true, { layout: true }),
    ],
    ["Report a layout problem", "Preview", reportFromFreeEdit],
    ["Fit map to view", "Preview", zoomFit],
    ["Toggle full window", "Preview", () => setFullWindow(!fullWindow())],
    ["Share this map", "Export", shareLink],
    ["Download SVG", "Export", exportSvg],
    ["Download PNG", "Export", exportPng],
    ["Download metro source", "Export", exportSourceFile],
    ["Report a problem", "Help", openReport],
  ]
    .map(([label, group, run]) => ({ label, group, run }))
    .concat(selectionCommands());
}

function visibleCommands() {
  const query = el("command-search").value.trim().toLowerCase();
  return commandList.filter(({ label, group }) =>
    `${label} ${group}`.toLowerCase().includes(query),
  );
}

function renderCommands() {
  const list = el("command-list");
  const actions = visibleCommands();
  commandSelection = Math.min(
    commandSelection,
    Math.max(0, actions.length - 1),
  );
  list.replaceChildren();
  actions.forEach((action, index) => {
    const button = document.createElement("button");
    button.className = `command-item${index === commandSelection ? " selected" : ""}`;
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", String(index === commandSelection));
    button.append(
      document.createTextNode(action.label),
      Object.assign(document.createElement("span"), {
        textContent: action.group,
      }),
    );
    button.addEventListener("mouseenter", () => highlightCommand(index));
    button.addEventListener("click", () => runCommand(action));
    list.append(button);
  });
}

function highlightCommand(index) {
  commandSelection = index;
  el("command-list")
    .querySelectorAll(".command-item")
    .forEach((item, i) => {
      item.classList.toggle("selected", i === index);
      item.setAttribute("aria-selected", String(i === index));
    });
}

function runCommand(action = visibleCommands()[commandSelection]) {
  if (!action) return;
  paletteReturnFocus = dialogReturnFocus.get(el("command-modal")) || null;
  closeCommands();
  try {
    action.run();
  } finally {
    paletteReturnFocus = null;
  }
}

function openCommands() {
  commandList = commandActions();
  commandSelection = 0;
  el("command-search").value = "";
  renderCommands();
  openDialog("command-modal", "command-search");
}

function closeCommands() {
  closeDialog("command-modal");
}

function handleCommandKeys(event) {
  const actions = visibleCommands();
  if (event.key === "ArrowDown") {
    event.preventDefault();
    highlightCommand(Math.min(actions.length - 1, commandSelection + 1));
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    highlightCommand(Math.max(0, commandSelection - 1));
  } else if (event.key === "Enter") {
    event.preventDefault();
    runCommand(actions[commandSelection]);
  } else if (event.key === "Escape") {
    event.preventDefault();
    closeCommands();
  }
}

function wireControls() {
  refreshRecents();
  updateDocumentState();
  showMobileView("source");
  el("example-select").addEventListener("change", (e) =>
    loadExample(e.target.value),
  );
  el("recent-select").addEventListener("change", (e) =>
    loadRecent(e.target.value),
  );
  el("btn-new").addEventListener("click", newDocument);
  el("btn-open").addEventListener("click", () => el("file-open").click());
  el("file-open").addEventListener("change", (event) => {
    openSourceFile(event.target.files[0]);
    event.target.value = "";
  });
  el("btn-undo").addEventListener("click", () => editor.undo());
  el("btn-redo").addEventListener("click", () => editor.redo());
  el("btn-commands").addEventListener("click", openCommands);
  el("boot-retry").addEventListener("click", boot);
  el("command-search").addEventListener("input", () => {
    commandSelection = 0;
    renderCommands();
  });
  el("command-search").addEventListener("keydown", handleCommandKeys);
  el("btn-map-settings").addEventListener("click", () =>
    setMapSettingsOpen(!mapSettingsOpen),
  );
  el("btn-map-settings").setAttribute("aria-pressed", String(mapSettingsOpen));
  el("btn-save-mmd").addEventListener("click", () => exportSourceFile());
  el("btn-save-mmd-raw").addEventListener("click", () =>
    exportSourceFile({ raw: true }),
  );
  el("btn-edit-help").addEventListener("click", openHelp);
  el("help-close").addEventListener("click", closeHelp);
  document.querySelectorAll(".menu").forEach((menu) =>
    menu.addEventListener("click", (event) => {
      if (event.target.closest(".menu-items button")) menu.open = false;
    }),
  );
  document.addEventListener("click", (event) => {
    document.querySelectorAll(".menu[open]").forEach((menu) => {
      if (!menu.contains(event.target)) menu.open = false;
    });
  });
  document
    .querySelectorAll(".mobile-view")
    .forEach((button) =>
      button.addEventListener("click", () =>
        showMobileView(button.dataset.view),
      ),
    );
  el("btn-theme-colors").addEventListener("click", useThemeColorsForAll);
  el("btn-reset-line-colors").addEventListener("click", useThemeColorsForAll);
  el("opt-theme").addEventListener("change", (e) =>
    setThemeDirective(e.target.value),
  );
  el("opt-mode").addEventListener("change", (e) =>
    setModeDirective(e.target.value),
  );
  DIRECTIVE_CONTROLS.forEach(([id, key, kind]) =>
    el(id).addEventListener("change", () =>
      applyDirectiveControl(id, key, kind),
    ),
  );
  el("opt-debug").addEventListener("change", doRender);
  Object.keys(SNIPPETS).forEach((id) =>
    el(id).addEventListener("click", () => insertSnippet(id)),
  );
  el("btn-svg").addEventListener("click", exportSvg);
  el("btn-png").addEventListener("click", exportPng);
  el("btn-share").addEventListener("click", shareLink);
  el("btn-copy-source").addEventListener("click", copySource);

  el("zoom-in").addEventListener("click", () => zoomBy(ZOOM_STEP));
  el("zoom-out").addEventListener("click", () => zoomBy(1 / ZOOM_STEP));
  el("zoom-fit").addEventListener("click", zoomFit);

  el("btn-report").addEventListener("click", openReport);
  el("report-cancel").addEventListener("click", closeReport);
  el("report-submit").addEventListener("click", submitReport);
  el("report-text").addEventListener("input", (e) => {
    el("report-submit").disabled = e.target.value.trim() === "";
  });

  el("btn-convert").addEventListener("click", openConvert);
  el("convert-cancel").addEventListener("click", closeConvert);
  el("convert-submit").addEventListener("click", submitConvert);

  el("btn-logo").addEventListener("click", openLogoPanel);
  el("logo-file").addEventListener("change", (e) =>
    handleLogoFile(e.target.files[0], "light"),
  );
  el("logo-file-dark").addEventListener("change", (e) =>
    handleLogoFile(e.target.files[0], "dark"),
  );
  el("logo-path").addEventListener("input", updateLogoSubmit);
  el("logo-cancel").addEventListener("click", closeLogo);
  el("logo-remove").addEventListener("click", removeLogo);
  el("logo-submit").addEventListener("click", submitLogo);

  el("welcome-import").addEventListener("click", () => {
    closeWelcome();
    openConvert();
  });
  el("welcome-new").addEventListener("click", () => {
    closeWelcome();
    replaceDocument(SEED, "Started a simple map");
  });
  el("welcome-example").addEventListener("click", () => {
    closeWelcome();
    el("example-select").focus();
  });
  el("welcome-continue").addEventListener("click", closeWelcome);

  wireDialogs();
  el("line-picker").addEventListener("keydown", onLinePickerKey);

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!document.querySelector("dialog[open]") && !e.defaultPrevented)
        editEscape();
      return;
    }
    if (e.key === "?" && !EMBED && !isTypingTarget(e.target)) {
      e.preventDefault();
      openHelp();
      return;
    }
    if (!(e.metaKey || e.ctrlKey)) return;
    if (EMBED && ["k", "s", "o"].includes(e.key.toLowerCase())) return;
    if (e.key.toLowerCase() === "k") {
      e.preventDefault();
      openCommands();
    } else if (e.key.toLowerCase() === "s") {
      e.preventDefault();
      exportSourceFile();
    } else if (e.key.toLowerCase() === "o") {
      e.preventDefault();
      el("file-open").click();
    } else if (
      ["z", "y"].includes(e.key.toLowerCase()) &&
      !isTypingTarget(e.target)
    ) {
      e.preventDefault();
      if (e.key.toLowerCase() === "y" || e.shiftKey) redoAny();
      else undoAny();
    }
  });

  wireFileDrop();
  wireEditTools();
  wireFullWindow();
  applyModeParam();
}

/* --------------------------- light / dark theme ----------------------- */
// Follow the docs site's preference (shared via the `starlight-theme`
// localStorage key) and stay independently toggleable. The page's color-scheme
// drives the inlined preview SVG's light-dark() chrome, so the map tracks the
// UI with no re-render.
function wireTheme() {
  const KEY = "starlight-theme";
  let stored = null;
  try {
    stored = storage.getItem(KEY);
  } catch {}
  const btn = el("btn-theme");
  const apply = (theme) => {
    document.documentElement.dataset.theme = theme;
    if (btn) btn.textContent = theme === "dark" ? "☀️" : "☾";
  };
  apply(
    stored === "light" || stored === "dark"
      ? stored
      : matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark"
        : "light",
  );
  if (btn) {
    btn.addEventListener("click", () => {
      const next =
        document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      try {
        storage.setItem(KEY, next);
      } catch {}
      apply(next);
    });
  }
  // A site theme switch recolours the map through CSS with no render, so the
  // lane swatches, which copy its drawn colours, are rebuilt here.
  new MutationObserver(() => {
    refreshLineOrder();
    renderPropPanel();
  }).observe(document.documentElement, { attributeFilter: ["data-theme"] });
}

wireTheme();
initEditor();
wireControls();
if (!EMBED) {
  loadExamples();
  loadBuildInfo();
}
window.addEventListener("pagehide", () => {
  if (editor) saveDraft();
});
boot();
if (!EMBED && "serviceWorker" in navigator) {
  navigator.serviceWorker.register("sw.js").catch(() => {});
}
