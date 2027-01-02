"use strict";

const PYODIDE_VERSION = "v0.27.2";

const PY_GLUE = `
import base64
import hashlib
import io
import json
import os
import posixpath
import re as _re
import warnings
from nf_metro.api import (
    editable_engine_plan,
    prepare_graph,
    render_editable,
    resolve_theme,
)
from nf_metro.convert import convert_nextflow_dag
from nf_metro.edits import compact_edits, edit_to_json, edits_from_json_list
from nf_metro.parser.model import PermissiveGuardWarning, split_guard_warnings
from nf_metro.render.style import is_adaptive
from nf_metro.themes import STYLE_NAMES, THEMES

_cached_graph = None
_cached_key = None
# The engine plan depends on the map and its render options, never on hand
# edits, so a drag reuses it (and the guard warnings building it raised).
_cached_plan = None
_cached_plan_key = None
_cached_plan_warnings = []
_RENDER_ONLY = frozenset({"animate", "directional"})
# The map is read as if its .mmd sat here: a %%metro logo: path written
# relative to the map's place in its repo names a file under this folder.
_SANDBOX = "/nfm"
_MAP_DIR = _SANDBOX + "/map"
_files = {}
_files_version = 0
_LOGO_RE = _re.compile(r"^\\s*%%metro\\s+logo:\\s*(.+)$", _re.MULTILINE)
_IMAGE_URI_RE = _re.compile(r"^data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\\s]*$")

def _sandbox_path(path):
    """Where *path*, relative to the map, lands; None when it escapes the sandbox."""
    if not isinstance(path, str) or not _is_local(path):
        return None
    full = posixpath.normpath(posixpath.join(_MAP_DIR, path))
    return full if full.startswith(_SANDBOX + "/") else None

def _write_file(path, data):
    full = _sandbox_path(path)
    if full is None:
        return False
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as handle:
        handle.write(data)
    return True

def _sync_files(files):
    """Make the sandbox hold exactly the uploaded images in *files*.

    *files* maps each path to an image data URI and is the whole set: a path
    absent from it is removed, so a placeholder takes its place. Only image
    data URIs at paths inside the sandbox are written; anything else in an
    edits file is ignored.
    """
    global _files_version
    if not isinstance(files, dict):
        return
    for path in [p for p in _files if p not in files]:
        del _files[path]
        _placeholder_sizes.pop(path, None)
        full = _sandbox_path(path)
        if full and os.path.isfile(full):
            os.remove(full)
        _files_version += 1
    for path, uri in files.items():
        if _files.get(path) == uri:
            continue
        if not isinstance(uri, str) or not _IMAGE_URI_RE.match(uri):
            continue
        try:
            data = base64.b64decode(uri.split(",", 1)[1])
        except ValueError:
            continue
        if _write_file(path, data):
            _files[path] = uri
            _files_version += 1

# The image size each placeholder was drawn for, by path; None for the
# default shape.
_placeholder_sizes = {}
_DEFAULT_PLACEHOLDER = (600, 260)

def _placeholder_shape(size):
    """Pixel size for a placeholder: the logo's aspect ratio, clamped to 1:10
    either way, with the short side at least 240 px and the long side at
    most 2400 px so the label stays legible."""
    if not size:
        return _DEFAULT_PLACEHOLDER
    ratio = min(max(size[0] / size[1], 0.1), 10.0)
    stretch = max(ratio, 1 / ratio)
    short = 240
    long_side = round(short * stretch)
    return (long_side, short) if ratio >= 1 else (short, long_side)

def _label_font(draw, text, width, height):
    from PIL import ImageFont
    size = max(10, min(height // 5, 40))
    while True:
        try:
            font = ImageFont.load_default(size=size)
        except (TypeError, OSError):
            return ImageFont.load_default()
        if size <= 10 or draw.textlength(text, font=font) <= width * 0.9:
            return font
        size -= 2

def _placeholder_png(label, size=None):
    from PIL import Image, ImageDraw
    w, h = _placeholder_shape(size)
    image = Image.new("RGBA", (w, h), (225, 225, 225, 255))
    draw = ImageDraw.Draw(image)
    grey = (140, 140, 140)
    for x in range(0, w, 24):
        draw.line([(x, 0), (x + 12, 0)], fill=grey, width=6)
        draw.line([(x, h - 1), (x + 12, h - 1)], fill=grey, width=6)
    for y in range(0, h, 24):
        draw.line([(0, y), (0, y + 12)], fill=grey, width=6)
        draw.line([(w - 1, y), (w - 1, y + 12)], fill=grey, width=6)
    text = "logo: " + label
    font = _label_font(draw, text, w, h)
    while len(text) > 8 and draw.textlength(text, font=font) > w * 0.9:
        text = text[:-2] + "\u2026"
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    origin = ((w - right - left) / 2, (h - bottom - top) / 2)
    draw.text(origin, text, fill=(90, 90, 90), font=font)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()

def _is_local(path):
    return bool(path) and ":" not in path.split("/")[0] and not posixpath.isabs(path)

def _sandboxed_logos(mmd):
    """The map with each relative logo path pointing into the sandbox."""
    def swap(match):
        paths = [p.strip() for p in match.group(1).split("|")]
        return "%%metro logo: " + " | ".join(_sandbox_path(p) or p for p in paths)
    return _LOGO_RE.sub(swap, mmd)

def _logo_placeholders(mmd, sizes):
    """Stand a placeholder in for each logo path with no uploaded file.

    *sizes* gives the pixel size of logos known only by size, so their
    placeholder takes the logo's aspect ratio. Returns the paths and the
    size each placeholder was drawn for.
    """
    missing = []
    sizes = sizes if isinstance(sizes, dict) else {}
    for match in _LOGO_RE.finditer(mmd):
        for raw in match.group(1).split("|"):
            path = raw.strip()
            full = _sandbox_path(path)
            if full is None or path in _files:
                continue
            size = sizes.get(path)
            if not (
                isinstance(size, list)
                and len(size) == 2
                and all(isinstance(n, int) and 0 < n <= 20000 for n in size)
            ):
                size = None
            stale = path not in _placeholder_sizes or _placeholder_sizes[path] != size
            if stale or not os.path.isfile(full):
                _write_file(path, _placeholder_png(posixpath.basename(path), size))
                _placeholder_sizes[path] = size
            missing.append([path, size])
    return missing
_MODE_RE = _re.compile(r"^\\s*%%metro\\s+mode:.*$", _re.MULTILINE)

def nfm_render(mmd, opts_json):
    global _cached_graph, _cached_key
    global _cached_plan, _cached_plan_key, _cached_plan_warnings
    opts = json.loads(opts_json)
    try:
        _sync_files(opts.get("files"))
        placeholders = _logo_placeholders(mmd, opts.get("logo_sizes"))
    except Exception as e:
        return json.dumps(
            {"ok": False, "error": f"{type(e).__name__}: {e}", "warnings": []}
        )
    all_layout = {k: v for k, v in (opts.get("layout_options") or {}).items() if v is not None}

    layout_geom = {k: v for k, v in all_layout.items() if k not in _RENDER_ONLY}
    render_only = {k: v for k, v in all_layout.items() if k in _RENDER_ONLY}

    # The map's own style line picks its theme, which the layout measures
    # with; the mode only colours it, so a mode change reuses the layout.
    mmd_norm = _MODE_RE.sub("", mmd).strip()
    cache_key = hashlib.md5((mmd_norm + "\\x00" + json.dumps(layout_geom, sort_keys=True) + "\\x00" + str(_files_version) + json.dumps(placeholders)).encode()).hexdigest()

    plan_key = hashlib.md5(
        json.dumps(
            [cache_key, render_only, opts.get("mode"), bool(opts.get("debug"))],
            sort_keys=True,
        ).encode()
    ).hexdigest()

    payload = None
    error = None
    guard_warnings = []
    caught = []
    try:
        if plan_key != _cached_plan_key:
            with warnings.catch_warnings(record=True) as caught:
                warnings.filterwarnings("always", category=PermissiveGuardWarning)
                if cache_key != _cached_key:
                    _cached_graph = prepare_graph(
                        _sandboxed_logos(mmd),
                        layout_options=layout_geom,
                    )
                    _cached_key = cache_key
                graph = _cached_graph
                for k, v in render_only.items():
                    setattr(graph, k, bool(v))
                theme_obj = resolve_theme(graph, opts.get("mode") or None)
                plan = editable_engine_plan(
                    graph, theme_obj, debug=bool(opts.get("debug"))
                )
            _cached_plan_warnings = [
                str(w.message) for w in split_guard_warnings(caught)[0]
            ]
            _cached_plan = plan
            _cached_plan_key = plan_key
        guard_warnings = _cached_plan_warnings
        payload = render_editable(
            _cached_plan,
            opts.get("edits") or [],
            opts.get("gestures") or [],
            include_baseline=opts.get("have_plan") != plan_key,
            rebase=opts.get("have_plan") != plan_key
            or opts.get("anchor") is not None,
            anchor=opts.get("anchor"),
            engine_svg=bool(opts.get("engine_svg")),
        )
        payload["plan_key"] = plan_key
        payload["logo_placeholders"] = [path for path, _size in placeholders]
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        guard_warnings = guard_warnings or [
            str(w.message) for w in split_guard_warnings(caught)[0]
        ]
        if _cached_plan_key != plan_key:
            # The plan is for an earlier source; compaction must not use it.
            _cached_plan = None
            _cached_plan_key = None

    if payload is not None:
        return json.dumps({"ok": True, **payload, "warnings": guard_warnings})
    return json.dumps({"ok": False, "error": error, "warnings": guard_warnings})

def nfm_theme_names():
    """The built-ins the theme picker offers: those with a light and a dark
    palette, so the Mode control means something. Others (transparent)
    still render when a map's %%metro theme: names them."""
    return json.dumps(sorted(n for n in STYLE_NAMES if is_adaptive(THEMES[n])))

def nfm_compact(edits_json):
    """The hand edits a saved map carries: those its drawing needs.

    The edits came back from rendering the cached plan, so they sit on it.
    """
    edits = json.loads(edits_json)
    if _cached_plan is None or not edits:
        return edits_json
    kept = compact_edits(_cached_plan, edits_from_json_list(edits))
    return json.dumps([edit_to_json(e) for e in kept])

def nfm_convert(nextflow_dag):
    try:
        return json.dumps({"ok": True, "mmd": convert_nextflow_dag(nextflow_dag)})
    except Exception as e:
        return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"})
`;

let pyodide;
let pyRender;
let pyConvert;
let pyCompact;

function progress(message, stage) {
  postMessage({ type: "progress", message, stage });
}

// What to install: the deployed wheel plus the dependency wheels the docs
// build pinned and shipped beside it (scripts/build_playground_lock.py), all
// from this origin, so micropip installs those versions without asking PyPI.
async function resolveRequirements() {
  const wheelUrl = (file) => new URL(`wheels/${file}`, self.location.href).href;
  try {
    const response = await fetch("wheels/index.json", { cache: "no-store" });
    if (response.ok) {
      const { wheel, pinned = [] } = await response.json();
      if (wheel) return [wheel, ...pinned].map(wheelUrl);
    }
  } catch (_) {
    // A deployed release can fall back to PyPI when no development wheel exists.
  }
  return ["nf-metro"];
}

// An embedding page serves the runtime itself: a folder holding Pyodide's
// module build, and every wheel to install, as URLs relative to this worker.
// Nothing is resolved or fetched from elsewhere.
async function loadHostedRuntime({ pyodide: folder, wheels }) {
  const here = (path) => new URL(path, self.location.href).href;
  const indexURL = here(folder).replace(/\/?$/, "/");
  const { loadPyodide: load } = await import(`${indexURL}pyodide.mjs`);
  pyodide = await load({ indexURL });
  progress("Installing nf-metro", "package");
  await pyodide.loadPackage(wheels.map(here));
}

async function loadCdnRuntime() {
  importScripts(
    `https://cdn.jsdelivr.net/pyodide/${PYODIDE_VERSION}/full/pyodide.js`,
  );
  pyodide = await loadPyodide({
    indexURL: `https://cdn.jsdelivr.net/pyodide/${PYODIDE_VERSION}/full/`,
  });
  progress("Installing nf-metro", "package");
  await pyodide.loadPackage("micropip");
  const micropip = pyodide.pyimport("micropip");
  // resvg-py is a compiled Rust extension with no wasm wheel, so micropip
  // cannot resolve it. The playground only ever renders SVG, and the module
  // that imports it (nf_metro.render.raster) is loaded lazily by the PNG path
  // alone, so a mock satisfies the resolver and is never touched.
  // Keep this version at or above pyproject's resvg-py floor, or micropip
  // rejects the mock as too old (the playground e2e run catches that).
  micropip.add_mock_package("resvg-py", "0.5.0");
  // av (PyAV) bundles native FFmpeg with no wasm wheel either -- same fix
  // as resvg-py above.
  micropip.add_mock_package("av", "13.0.0");
  await micropip.install(await resolveRequirements());
}

async function boot(runtime) {
  progress("Loading the browser runtime", "runtime");
  await (runtime ? loadHostedRuntime(runtime) : loadCdnRuntime());
  pyodide.runPython(PY_GLUE);
  pyRender = pyodide.globals.get("nfm_render");
  pyConvert = pyodide.globals.get("nfm_convert");
  pyCompact = pyodide.globals.get("nfm_compact");
  const version = pyodide.runPython("import nf_metro; nf_metro.__version__");
  const themes = JSON.parse(pyodide.globals.get("nfm_theme_names")());
  postMessage({ type: "ready", version, themes });
}

self.onmessage = async ({ data }) => {
  const { type, id } = data;
  try {
    if (type === "boot") {
      await boot(data.runtime);
      return;
    }
    if (type === "render") {
      const started = performance.now();
      const result = JSON.parse(pyRender(data.mmd, data.options));
      postMessage({
        type: "render-result",
        id,
        result,
        duration: Math.round(performance.now() - started),
      });
      return;
    }
    if (type === "convert") {
      postMessage({
        type: "convert-result",
        id,
        result: JSON.parse(pyConvert(data.source)),
      });
      return;
    }
    if (type === "compact") {
      postMessage({
        type: "compact-result",
        id,
        result: JSON.parse(pyCompact(data.edits)),
      });
    }
  } catch (error) {
    postMessage({
      type: type === "boot" ? "boot-error" : "worker-error",
      id,
      operation: type,
      error: String(error),
      fatal: type !== "boot" && !runtimeAlive(),
    });
  }
};

// After a fatal error (out of memory, a wasm trap) Pyodide refuses to run
// anything more, and only a fresh worker recovers.
function runtimeAlive() {
  try {
    pyodide.runPython("0");
    return true;
  } catch (_) {
    return false;
  }
}
