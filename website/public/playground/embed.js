"use strict";

// The playground inside another site's page. The page around the iframe owns
// the map: it sends one to edit, stores every change it is told about and
// keeps the undo history, so this side stores nothing. Loaded after app.js, by
// the page scripts/build-embed.mjs writes.
//
// Messages are plain objects with a `type`, exchanged only with a parent on
// this page's own origin. They take effect in the order sent.
//
// `load` in a message to the host is the number of the `load` it belongs to,
// counting from 1. Every `load` is answered by a `busy` carrying its number.
//
// From the host:
//   load   {source, files?, readOnly?}  show this map, in place of the last;
//            `files` holds logo images as data URIs by the path the map names
//   theme  {theme: "light" | "dark"}
//   select {station}                    select a station; null for none
//   edit   {edits: [...]}               change the source, as one change:
//     {op: "add-station", label, section?, pattern?, from?, to?, line?}
//     {op: "delete-station", station}   its neighbours are joined up
//     {op: "link", station, pattern}    add a %%metro process: line
//     {op: "unlink", station, pattern?} remove one, or all of the station's
//     {op: "ignore", pattern}           add a %%metro process_ignore: line
//            a list with any op that can't be applied is ignored
//
// To the host:
//   ready                               messages can be sent
//   busy    {busy, load}                true from a change being made here until
//            its `change` is sent, or there turns out to be none; removing the
//            iframe before then loses it
//   change  {source, load}              the map as a file, hand edits included
//   drawing {source, svg, error, missingLogos, load}
//            what that source draws, or why it can't be drawn; a logo with no
//            image is drawn as a placeholder and named in missingLogos
//   undo, redo                          the keys were pressed in here; sent
//            after any change made before them
//   failed  {error}                     the renderer couldn't start
(() => {
  // A change is sent with its drawing, so that what the drawing adds to it (a
  // turned section's hand edit) is part of the same change; without one by
  // then, it is sent alone.
  const PUBLISH_DELAY = 3000;
  const send = (message) => parent.postMessage(message, location.origin);

  // The file's text as the host last sent or was sent it; null while a map
  // loads.
  let hostText = null;
  let eol = "\n";
  let readOnly = false;
  // Loads received, and loads begun: the second is the number of the map
  // shown, and async work of an earlier one is dropped.
  let loads = 0;
  let generation = 0;
  // An edits line this renderer can't read, and the documentGeneration of the
  // map it came in.
  let unreadable = null;
  let edited = false;
  let busy = false;
  let busyLoad = 0;
  let timer = null;
  let publishing = Promise.resolve();
  // Edits waiting their turn, which are changes being made.
  let queuedEdits = 0;

  function setBusy(next) {
    const state = next || queuedEdits > 0;
    if (busy === state && busyLoad === loads) return;
    busy = state;
    busyLoad = loads;
    send({ type: "busy", busy, load: loads });
  }

  function settleBusy() {
    if (!edited && !pendingGestures.length) setBusy(false);
  }

  async function publishChange() {
    await sendChange();
    settleBusy();
  }

  async function sendChange() {
    clearTimeout(timer);
    if (!edited) return;
    const mine = generation;
    edited = false;
    let text = await sourceWithEdits(editor.getValue());
    if (mine !== generation) return;
    // A file holds one edits line, so hand edits made here take its place.
    if (
      unreadable?.generation === documentGeneration &&
      splitEmbeddedEdits(text).payload === null
    )
      text = `${text.trimEnd()}\n\n${unreadable.line}\n`;
    const source = eol === "\n" ? text : text.replace(/\n/g, eol);
    if (source === hostText) return;
    hostText = source;
    send({ type: "change", source, load: generation });
  }

  // One at a time, so changes and drawings reach the host in order.
  const publish = (step) => {
    publishing = publishing.then(step).catch((error) => {
      console.error(error);
    });
    return publishing;
  };

  host.edited = () => {
    if (readOnly || hostText === null) return;
    edited = true;
    setBusy(true);
    clearTimeout(timer);
    timer = setTimeout(() => publish(publishChange), PUBLISH_DELAY);
  };

  host.drawn = (result) => {
    // A newer render is on its way, and it reports instead.
    if (renderInFlight || hostText === null) return;
    // The map on show is the one loaded last.
    if (result.svg) el("preview").inert = false;
    const drawn = inFlightSource;
    const mine = generation;
    const mode = declaredMode();
    const svg = !result.ok
      ? null
      : mode
        ? pinColorScheme(result.svg, mode)
        : result.svg;
    publish(async () => {
      await publishChange();
      if (mine !== generation || edited || editor.getValue() !== drawn) return;
      send({
        type: "drawing",
        load: mine,
        source: hostText,
        svg,
        error: result.ok ? null : result.error,
        missingLogos: result.logo_placeholders || [],
      });
    });
  };

  // A move made by hand is a change only once the renderer has drawn it.
  const publishNow = () =>
    publish(async () => {
      await gesturesDrawn();
      await publishChange();
    });
  host.gesture = () => {
    setBusy(true);
    publishNow();
  };
  // An undo or redo belongs to the map the keys were pressed on.
  const askHost = (type) => () => {
    if (readOnly || hostText === null) return;
    const mine = generation;
    publishNow().then(() => {
      if (mine === generation) send({ type });
    });
  };
  host.undo = askHost("undo");
  host.redo = askHost("redo");
  host.unreadableEdits = (line) => {
    unreadable = { line, generation: documentGeneration };
  };
  host.failed = (error) => send({ type: "failed", error });

  // The user is going to the page around the iframe, which may take it away.
  window.addEventListener("blur", publishNow);

  async function load({ source, files, readOnly: locked = false }) {
    generation += 1;
    if (typeof source !== "string") return;
    // Nothing of the map shown is a change from here on, including what is
    // drawn while the next one's hand edits are read.
    hostText = null;
    edited = false;
    clearTimeout(timer);
    discardFreeEdits();
    // The picture is of the replaced map until the next one is drawn.
    el("preview").inert = true;
    setBusy(false);
    const first = !hasDocument;
    const text = source.replace(/\r\n?/g, "\n");
    const { source: body, payload, line } = splitEmbeddedEdits(text);
    let edits = [];
    let unread = null;
    if (payload !== null) {
      try {
        edits = await decodeEmbeddedEdits(payload);
      } catch (_) {
        unread = line;
        toast("This map's hand edits couldn't be read");
      }
    }
    readOnly = locked;
    document.documentElement.toggleAttribute("data-nfm-readonly", readOnly);
    if (readOnly) setMode("select");
    eol = source.includes("\r\n") ? "\r\n" : "\n";
    adoptFreeEdits(edits);
    if (unread) host.unreadableEdits(unread);
    setLogoFiles(acceptedLogoFiles(files));
    editor.setValue(body);
    editor.clearHistory();
    hasDocument = true;
    hostText = source;
    if (first) setSourceHidden(true);
    doRender();
  }

  /* ------------------------------ host edits ------------------------------ */

  const stationId = (label) => {
    const base = label.toLowerCase().replace(/[^a-z0-9_]+/g, "_");
    const id = /^[a-z_]/.test(base) ? base : `n_${base}`;
    const taken = existingIds();
    if (!taken.has(id)) return id;
    let n = 2;
    while (taken.has(`${id}_${n}`)) n++;
    return `${id}_${n}`;
  };

  // The line a new edge joins: one that already runs through the station at
  // its other end.
  const lineThrough = (station) =>
    parseEdges().find((e) => e.src === station || e.tgt === station)?.lines[0];

  // A value that fills part of one line of a map file.
  const isText = (value) =>
    typeof value === "string" && !/[\r\n]/.test(value) && value.trim() !== "";
  const isTexts = (value) => Array.isArray(value) && value.every(isText);
  const isSection = (id) => isText(id) && Boolean(findSectionBlock(id));
  const optional = (test) => (value) => value == null || test(value);
  const FIELDS = {
    "add-station": {
      label: isText,
      section: optional(isSection),
      pattern: optional(isText),
      from: optional(isTexts),
      to: optional(isTexts),
      line: optional(isText),
    },
    "delete-station": { station: isText },
    link: { station: isText, pattern: isText },
    unlink: { station: isText, pattern: optional(isText) },
    ignore: { pattern: isText },
  };
  const canApply = (edit) =>
    Object.hasOwn(FIELDS, edit?.op) &&
    Object.entries(FIELDS[edit.op]).every(([name, test]) => test(edit[name]));

  const isIgnored = (pattern) =>
    docLines().some(
      (l) =>
        l.match(/^\s*%%metro\s+process_ignore:\s*(.*?)\s*$/)?.[1] === pattern,
    );

  const OPS = {
    "add-station"({ label, section, pattern, from, to, line }) {
      const id = stationId(label);
      const block = section ? findSectionBlock(section) : null;
      const declaration = `${id}[${label.replace(/[[\]]/g, " ")}]`;
      if (block) insertLineAt(block.end, `        ${declaration}`);
      else {
        const last = editor.lastLine();
        const end = { line: last, ch: editor.getLine(last).length };
        const lead = end.ch ? "\n" : "";
        editor.replaceRange(`${lead}    ${declaration}\n`, end);
      }
      const fallback = line || parseLineDefs()[0]?.id;
      const taken = existingIds();
      for (const other of from ?? [])
        if (taken.has(other))
          connect(other, id, lineThrough(other) || fallback);
      for (const other of to ?? [])
        if (taken.has(other))
          connect(id, other, lineThrough(other) || fallback);
      if (pattern) OPS.link({ station: id, pattern });
      return id;
    },
    "delete-station"({ station }) {
      const edges = parseEdges();
      const into = edges.filter((e) => e.tgt === station && e.src !== station);
      const out = edges.filter((e) => e.src === station && e.tgt !== station);
      deleteStation(station);
      for (const a of into)
        for (const b of out) {
          const shared = a.lines.filter((l) => b.lines.includes(l));
          const joined = parseEdges().some(
            (e) => e.src === a.src && e.tgt === b.tgt,
          );
          if (!joined) connect(a.src, b.tgt, shared.join(","));
        }
    },
    link({ station, pattern }) {
      const wanted = pattern.trim();
      if (!processLinkLines(station, wanted).length)
        insertDirective(`%%metro process: ${station} | ${wanted}`);
    },
    unlink({ station, pattern }) {
      removeLines(processLinkLines(station, pattern?.trim() ?? null));
    },
    ignore({ pattern }) {
      const wanted = pattern.trim();
      if (!isIgnored(wanted))
        insertDirective(`%%metro process_ignore: ${wanted}`);
    },
  };

  function applyEdits({ edits }) {
    if (readOnly || !hasDocument) return;
    if (!Array.isArray(edits) || !edits.every(canApply)) {
      console.warn("Ignored edits that can't all be applied", edits);
      return;
    }
    let added = null;
    editor.operation(() => {
      for (const edit of edits) added = OPS[edit.op](edit) ?? added;
    });
    publishNow();
    doRender();
    if (added) setSelection({ kind: "station", id: added });
  }

  const HANDLERS = {
    load,
    edit: applyEdits,
    theme({ theme }) {
      document.documentElement.dataset.theme =
        theme === "light" ? "light" : "dark";
    },
    select({ station }) {
      if (!optional(isText)(station)) return;
      if (editMode !== "select") setMode("select");
      if (station) setSelection({ kind: "station", id: station });
      else clearSelection();
    },
  };

  // Each message is handled once those before it are done.
  let handled = Promise.resolve();
  window.addEventListener("message", (event) => {
    if (event.source !== parent || event.origin !== location.origin) return;
    const type = event.data?.type;
    if (!Object.hasOwn(HANDLERS, type)) return;
    if (type === "load") {
      loads += 1;
      setBusy(busy);
    }
    // An edit arriving while a map loads waits for it.
    const queued = type === "edit" && loads > 0 && hostText === null;
    if (queued) {
      queuedEdits += 1;
      setBusy(true);
    }
    handled = handled
      .then(() => {
        if (queued) queuedEdits -= 1;
        return HANDLERS[type](event.data);
      })
      .catch((error) => console.error(error))
      .finally(() => {
        // The edit's change is published first.
        if (queued) publish(settleBusy);
      });
  });

  // A file dragged onto a read-only map is refused, rather than opened in its
  // place or by the browser.
  const refuseFile = (event) => {
    if (!readOnly) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "none";
  };
  for (const type of ["dragenter", "dragover", "drop"])
    window.addEventListener(type, refuseFile, true);

  // A map shown read-only can be zoomed and scrolled, and nothing else.
  const blockWhenLocked = (event) => {
    if (readOnly) event.stopPropagation();
  };
  for (const type of ["pointerdown", "click", "dblclick", "keydown"])
    el("preview").parentElement.addEventListener(type, blockWhenLocked, true);

  send({ type: "ready" });
})();
