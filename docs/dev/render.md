---
title: "Render"
description: How a laid-out MetroGraph becomes an SVG, including animation, bridges, legends, and themes.
sidebar:
  order: 9
---

Rendering has two steps.
First, `build_render_plan` copies a laid-out `MetroGraph` and finishes the render-specific geometry.
It stores the result in an immutable `RenderPlan`.
Second, an emitter turns that plan into SVG or HTML.

The split prevents rendering from changing the caller's graph, and it gives validators and metrics the exact geometry used to draw the output.
The plan stores the resolved theme and every setting that affects geometry.
Emitters accept only output options such as animation and responsive sizing.

The main entry point is `render_svg` in [`src/nf_metro/render/svg.py`](https://github.com/seqeralabs/nf-metro/blob/main/src/nf_metro/render/svg.py), which performs both steps and returns an SVG string.
Callers that need to reuse a plan can call `build_render_plan`, `emit_render_plan`, or `emit_render_plan_html` directly.

The internal [candidate executor](/nf-metro/dev/candidate_execution/) observes the route plan used by the final `RenderPlan`.
That matters when render-time geometry settling causes a reroute, because acceptance evidence must describe the SVG that was actually emitted rather than an earlier routing pass.

`build_render_plan` makes one deep copy of the graph.
Render-specific routing, label placement, and section adjustments run on this private copy.
A private copy is safer than changing the caller's graph and trying to restore it after an error.
Across three representative maps the copy took 1.8 to 2.2 ms, or 1.6% to 2.8% of the combined plan-build and SVG-emission time.

## Deterministic text metrics

`src/nf_metro/text_metrics.py` owns text advances, ink bounds, line heights, and reserved widths.
Each measurement carries a semantic role, such as station label, section header, legend entry, or icon caption.
That keeps the safety margin for each use explicit while sharing one deterministic measurement path.

The default SVG mode keeps the Helvetica-family output and its conservative per-role reservations.
Because its proportional advance table is bundled in the package, layout never searches the host for an installed font.
`--embed-font` and `--text-to-paths` instead select exact Inter metrics from generated tables shipped in `src/nf_metro/_inter_metrics.py`.
Those tables come from the same bundled Inter Regular and Bold WOFF2 files used by the output, and weights 600, 700, and `bold` all select Inter Bold.
Unsupported characters use the advance, bounds, and outline of the visible `?` replacement.

The runtime path has no FontTools dependency.
Maintainers can regenerate the tables after intentionally replacing the bundled fonts with:

```bash
python scripts/build_text_metrics.py
```

The generator requires FontTools with WOFF2 support.
Commit the generated table alongside the font files so metrics and portable output cannot drift apart.

## SVG generation (`svg.py`)

`render_svg(graph, theme, ...)` is the top-level call.
It:

1. Scales theme fonts by `graph.font_scale`, which the `%%metro font_scale:` directive or the `--font-scale` CLI flag sets.
   It also scales stroke widths and station pills by `graph.stroke_scale`.
   Layout reserves space with the same scale values.
2. Builds a `RenderPlan` from a private graph copy.
3. Calls `emit_render_plan`, which draws the plan with `drawsvg`.
4. If `graph.animate` is set, or `--animate` was passed, calls `render_animation` from `animate.py` to add traveling balls.
5. If requested, embeds the plan's node, group, region, marker, and canvas geometry as a manifest.

`apply_route_offsets(routes, station_offsets)` lives in `layout/routing/common.py`.
It separates a route bundle into parallel tracks, using the per-station offsets from `compute_station_offsets` in `routing/offsets.py`.
Animation uses the same offset paths.

### Draw order

`emit_render_plan` draws in layers:

1. **Section boxes.** Rounded rectangles with optional section labels and tick marks for group labels.
2. **Edges.** Polylines from `RoutedPath.points`, with rounded corners drawn as circular arcs (cubic Bézier circle approximations, `corner_arc_controls` in `routing/corners.py`) between the tangent points that file computes.
   Concentric lanes stay one lane step apart, within a fraction of a percent, at every turn angle.
   Where `compute_bridges` identifies a non-merging crossing, `_render_bridged_edge` draws the under-route with a gap (see [Bridges](#bridges-bridgespy)).
3. **Station markers.** Pill-shaped rectangles, or circles and squares for alternative marker styles.
   Rail-mode interchange stations span several rails and are drawn by `_render_rail_pill`.
4. **Icons.** File, files, and folder icons for off-track input nodes, drawn by `icons.py`.
5. **Labels.** Placed by `layout/labels.py` and rendered with optional line-wrapping, positioned above or beside their station.
6. **Legend.** Drawn by `legend.py` and auto-positioned to avoid overlapping section boxes and routes.
   Override its position with `%%metro legend:`, or set it to `"none"` to suppress it for the HTML output mode.

### Canvas sizing

The canvas is a first-quadrant frame.
Its `viewBox` always starts at `0 0` so overlays can share it without an outer transform (see [`manifest/__init__.py`](https://github.com/seqeralabs/nf-metro/blob/main/src/nf_metro/manifest/__init__.py)).
Width and height come from `_compute_canvas_bounds` plus a margin: `CANVAS_PADDING` on the right and the watermark band at the bottom.
The far edges therefore grow to hold whatever the render draws.

The near edges cannot grow, so the map moves instead.
`_settle_once_on_the_canvas` settles the laid-out graph once, then `_canvas_placement` measures the ink that lands outside the section-box envelope on the left or top.
That ink is typically an inter-row return band wrapping around the first box of a row, or a bundle rising over the top of one.
The canvas grows on that side by the shortfall, and `_move_onto_the_canvas` moves the settled geometry so the grown corner is the origin: one uniform translation of the graph (`translate_graph` in `layout/phases/canvas.py`, which owns the full set of absolute coordinates a graph carries), the routes and labels, the published plan (`RoutePlan.translated`) and the settlement (`EnvelopeSettlement.translated`).
Each record that names a canvas coordinate moves it by the same amount, so the published records are the ones a layout at the moved position publishes.
Nothing is routed after the move, because no routing decision reads where the canvas edge is: a margin with no section beyond it is headroom the canvas grows to fit (`section_lies_before`).
A run takes the headroom above the topmost row only where the lane plan's approach record sends it round above (`_takes_gap_above`, and the corridor record's legs for a RIGHT entry wrap), or, with no recorded side of its own, to join a run into its entry that the record sends round above.
A map that draws nothing outside its box envelope never moves.

The room such a run is owed is `CANVAS_ORIGIN_MARGIN` rather than `CANVAS_PADDING`.
The near sides already have something placed against them, namely the first section's box edge and the header badge above its top.
A run settled anywhere else would read as a second boundary beside that one.
The far sides have nothing placed against them, and they keep the flat padding.

`_content_origin` reports the left and top edges that the move settles on: the box envelope, carried outwards by any run drawn past it.
A decoration the author left unpinned is placed against those edges rather than against a box.
The legend therefore sits flush with the content whether a box or a run defines the boundary.
An authored pin, whether `legend: x,y`, `| canvas`, or `| dx,dy`, is placed as written.

## Bridges (`bridges.py`)

Two distinct metro lines may cross at a point that is not a shared station, port, junction, or merge.
Drawn plainly, that reads as an interchange.
`compute_bridges` resolves the ambiguity by inserting a short gap in the under-route where it passes beneath the over-route.

`compute_bridges(graph, routes)` takes the assembled polylines, with offsets already applied, and:

1. Identifies all genuine pairwise crossings, ignoring crossings between the same line, crossings at shared endpoints, and crossings within `BRIDGE_NODE_TOLERANCE` of any node.
2. For same-line crossings, distinguishes a fan-in or fan-out from an independent self-crossing that needs a bridge.
   Fan legs share a common ancestor and rejoin at a common descendant.
3. Groups nearby crossings into clusters and assigns "over" and "under" by 2-coloring the cluster graph.
4. Returns a list of `BridgeBreak` objects, one per under-route segment, each recording the segment index and the `cut_a`/`cut_b` endpoints of the span to omit.

The drawing half lives in `svg.py`, where `_render_bridged_edge` splits the polyline at the gap span and renders each piece separately.

## Interactive HTML (`html.py`)

`render_html(graph, theme, ...)` builds a plan without an SVG legend, because the HTML side panel replaces it.
It then passes the plan to `emit_render_plan_html` and returns a complete HTML page.

The HTML output has two delivery modes:

- **Standalone page** (`_STANDALONE_TEMPLATE`): a full `<!DOCTYPE html>` document with a two-column layout, canvas on the left and legend panel on the right.
  It supports pan and zoom, station tooltips, and an embed modal that generates copy-paste snippets.
  Per-line focus dims everything but the selected line chip and zooms to what remains visible.
- **Inline embed snippet** (`_INLINE_TEMPLATE`, through `_build_inline_snippet`): a `<div>` with scoped CSS and an IIFE, which pastes into any HTML host such as MkDocs, Confluence, or a blog template without hosting a separate file.

Both modes use the same driver from `get_driver_js`.
The interaction behavior is identical.
The embed snippet scopes CSS under a per-render hash (`.nfmm-<sha1[:8]>`) so multiple maps can coexist on one page.

## Manifest (`manifest.py`)

Plan construction maps the final render geometry onto the [embedded-manifest standard](/nf-metro/manifest/): stations become nodes, lines become groups, and sections become regions (by id and label; the manifest carries no section boxes).
The manifest is serialized to JSON and injected as a `<metadata>` element inside the SVG, keyed by `MANIFEST_ELEMENT_ID`.

The tool-neutral serialization and deserialization logic lives in `nf_metro.manifest`, a dependency-free package built to be lifted into its own distribution.
`render/manifest.py` is the thin nf-metro-specific adapter.
It imports from `nf_metro.manifest` and holds only `build_manifest`, which maps a laid-out graph onto the standard's vocabulary.

`manifest_metadata_svg(manifest)` returns the raw SVG `<metadata>` XML string for cases where the caller assembles the SVG element manually.

## Render-geometry validation (`validate.py`)

Layout guards run before rendering applies line offsets and final label adjustments.
Some problems therefore appear only in the finished SVG.
An offset can move a line across a label, for example.

`validate_render(svg)` checks the finished output.
It reads station markers from the embedded manifest, routes from the drawn path elements, and labels from the drawn text elements.
It then runs four checks:

- **label-strike** finds lines drawn through station-label text, using `segment_strikes_label` at the rendered font size.
- **marker-cross** flags a route segment through a non-consumer station's marker.
  A station that carries the line is exempt, as are rail interchanges, where lines are meant to pass through the markers.
- **offset-collapse** flags two distinct lines drawn flush where the offset plan placed them at least one `OFFSET_STEP` apart.
  Lines assigned to the same slot may share a track by design.
- **chevron-off-stroke** flags a `--directional` chevron whose center is off its own line's painted centreline, or whose heading departs from that stroke's downstream tangent, or whose ink reaches into one of its line's bridge gaps.
  The stroke is read back with its rounded corners, so a chevron inside a rounded corner is measured against the curve.

The label, marker and chevron checks need only the SVG, and they run in `validate-svg --geometry` and `render --validate`.
The offset check also needs the original `RenderPlan`.
To enable it, call `validate_render(svg, plan=plan)`.

## Animation (`animate.py`)

`render_animation(d, graph, routes, station_offsets, theme)` appends animated `<circle>` elements to an existing `drawsvg.Drawing`.
CSS `offset-path` and `@keyframes` move each circle along its line.
`emit_render_plan` calls it when `animate` is `True`.

`animate.py` uses CSS animation rather than SMIL `<animateMotion>` because SMIL does not run when a host page injects an SVG through `innerHTML`, as happens in the playground preview, the inline embed snippet, and any host that inlines an exported map.
The timeline advances but the motion is never sampled, and every ball freezes at its path start.
CSS `offset-path` animates whether the SVG is opened standalone, referenced from `<img>`, or inlined.

A dot is one route through a line's graph: a full path from a root of the line to a sink.
`animation_waves.py` decides which routes dots take, and `animate.py` times them.

**Waves.** Dots leave in waves.
At each fork, the branches are grouped by where they first rejoin, ranked by a stable topological order of the line.
Branches that rejoin take turns: each wave sends one dot down one of them, and the next wave moves to the next, so every alternative gets an equal share.
Each distinct rejoin node is one turn-taking level with its own counter, and groups that rejoin only further downstream nest as one alternative of a later level.
Groups that never rejoin are cloned: every one of them gets a dot in every wave.
A virtual root joins the real roots of the line, so roots that merge take turns and roots that never merge each start a dot.
A tree whose forks never rejoin therefore sends exactly one dot down every root-to-leaf path in every wave.

A round is the number of waves after which every counter is back at zero together, or, when that takes more than twelve waves, the number that uses every edge of the line at least once.

**Cycle and loop.** The cycle is the at-speed travel time of the longest route any sent wave takes, including routes that cross a gap in the drawn geometry as several pieces.
The loop is a whole number of cycles: the largest round of any line, capped at `floor(60s / cycle)` and at least one.
A single cycle longer than 60 seconds is its own loop.
Each line sends the smallest multiple of its round that fills the loop, times `animation_balls_per_line`, with departures spread evenly over the loop.
Every rotation starts from its first alternative at the top of the loop, so the loop seam is exact.

**One dot.** A dot departs, travels its route at the theme speed, holds at the terminus, and is hidden once it has been visible for one cycle.
The hide is rounded up to the CSS keyframe precision, so a dot may linger at its terminus a few milliseconds past its cycle but never vanishes before it, and the loop never shows fewer dots than are alive at a wave boundary.
When a route is split into pieces, each later piece departs as the one before arrives, and only the last piece holds.
A dot visible for the whole loop needs no hide, and uses the plain three-stop `@keyframes` with a terminus hold.
In a longer loop a dot's `@keyframes` also step its opacity to zero when its life ends, and its negative `animation-delay` places the start of the animation at the dot's departure.

### Raster frames of the animation (`video.py`)

No rasterizer evaluates CSS, so a GIF or MP4 of the map cannot be "the animated SVG, rendered at time _t_": resvg would park every ball at its path start.
`video.py` draws the frames instead.

`build_animation_timeline` is the single source for both outputs.
It returns the cycle, the loop, and a `Dot` for every ball: its flattened track, departure, lifetime, and `move_frac`.
Seconds and keyframe percentages are rounded inside the timeline to the precision the CSS writes, so `render_animation` and `ball_positions` read the same numbers.
Sampling a ball at a moment of the loop is then the browser's own arithmetic: the dot's age says whether it is still visible and how far along the track it is, and `point_at` walks the polyline by distance the way `offset-distance` does.

To keep the picture identical, the SVG is emitted once with `animation_frame_slot` set.
`render_animation` then writes `FRAME_SLOT`, a comment, where the balls and their `@keyframes` would go, and each frame substitutes that comment for its own static `<circle>` elements.
The slot sits at the balls' place in the drawing order, so a frame stacks them behind the station markers exactly as the animation does, and the whole map is laid out and emitted once for the entire loop.

The sequence covers `[0, 1)` of one loop, stopping a frame short of repeating frame 0, so the loop wraps without a stutter.

All four containers are muxed by PyAV, which ships FFmpeg in its own wheels, so no encoder has to be found on `PATH`.
Frames reach the encoder one at a time, which is why a long loop never exists all at once.
GIF frames are palette-indexed (`pal8`) with a shared palette Pillow quantizes from the first frame, so the encoder writes the adaptive palette rather than picking a fixed one; the other three take RGB frames.
The per-frame delay for GIF and WebP comes from the presentation timestamps in `_frame_ticks`, which round the running total rather than each frame, keeping the loop the length that was asked for.
That tick time base has to be set on the stream's codec context: set on the stream instead, the muxer rescales from the nominal frame rate and an 8-second loop plays for 66.

## Theming (`style.py`, `themes/`)

`Theme` in `style.py` is the theme schema: one keyword-only dataclass whose fields are every visual setting a theme can carry.
Each field's metadata records its description and reference group, whether it is a color, and its allowed values.
`themes/schema.py` generates the JSON Schema theme files are validated against from it, and `scripts/theme_docs.py` writes that schema to `themes/theme.schema.json` and the field reference into `docs/themes.mdx` (both checked by `tests/test_theme_schema.py`).
`CHROME` beside the dataclass maps each chrome color to its `--nfm-map-*` custom property and the classes and properties it paints, for `_inject_chrome_css`.

Built-in themes are YAML files in `src/nf_metro/themes/` (`default.yaml`, `seqera.yaml`, `london_tube.yaml`, `transparent.yaml`), loaded by the same loader as user theme files (`themes/stack.py`), without re-validation (the test suite validates them).
A `style`/`--theme` value is a stack of names and files.
`resolve_stack` lays the stack over the `default` base and merges each mode separately into an immutable `ResolvedTheme` holding the light theme, the dark theme and the stack's layout options.
`merge_layers` fills every empty derived color (icon and badge colors from the station colors, `knockout_fill` from the opaque background), so a resolved `Theme`'s fields are all concrete and the renderer reads them directly.
A stack of built-in names is memoised, so a name always resolves to the same objects.

Every resolved theme carries `mode_colors`, the light and dark value of every color field, so the renderer emits chrome as CSS `light-dark(<light>, <dark>)` without looking anything up, and a pair that matches emits the plain value.
A station color reaches the stylesheet only when its two values differ; otherwise the baked attribute is right in both modes.
`--no-chrome-css` bakes one concrete palette for consumers that cannot parse `light-dark()`.

`themes.bound_stack(graph, theme)` resolves the stack a graph lays out and renders with and binds it on the graph (`MetroGraph.resolved_theme`): the caller's `--theme` (or a per-output `theme=`), else the map's `%%metro theme:`.
`resolve_theme(graph, mode)` bakes it in one mode.
`api.apply_theme_layout` writes the stack's `layout:` options the map's directives left unset (`MetroGraph.directive_options`); explicit caller options are applied after it.

Layout reserves room for the theme's sizes: `compute_layout` records the station radius and outline, label size, icon size, line width, chevron size, scales and spacing options it laid out with as one `LayoutMetrics` on the graph (`MetroGraph.layout_metrics`), and `layout/pass_metrics.py` serves them to geometry helpers through one context.
Every later measurement of that geometry (render settlement, guards, validators) binds the graph's recorded metrics through `graph_layout_context`, never the render theme's, so a layout can be drawn in another theme: its colors and glyphs follow the render theme while its geometry keeps its layout's.
Sizes are the same in both palettes, so one layout serves every mode a render bakes.

To add a built-in theme, add a YAML file, list it in `_BUILTIN_FILES` in `themes/__init__.py`, and add a gallery example.

## Module map

| Module               | Responsibility                                                                                                                        |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `plan.py`            | Immutable `RenderPlan` data and conversion helpers                                                                                    |
| `svg.py`             | `render_svg`, plan construction, SVG output, and drawing passes                                                                       |
| `bridges.py`         | `compute_bridges` - detects genuine non-merging crossings and returns `BridgeBreak` gap spans. Drawing is in `svg.py`                 |
| `html.py`            | `render_html` - standalone HTML page and inline embed snippet around the SVG                                                          |
| `manifest.py`        | nf-metro adapter for the embedded-manifest standard. `build_manifest`, `manifest_metadata_svg`                                        |
| `validate.py`        | `validate_render` - render-geometry guards that read the drawn SVG (markers, route ink, label ink) as their own oracle                |
| `animate.py`         | `render_animation` - animated dots via CSS `offset-path` + `@keyframes`; `build_animation_timeline` - the same dots, sampleable       |
| `animation_waves.py` | which routes the dots of a line take, wave by wave (turn-taking at rejoining forks, cloning elsewhere)                                |
| `video.py`           | `write_animation` - a looping GIF/WebP/MP4/WebM of the animation, one rasterized frame per moment of the loop, muxed through PyAV     |
| `style.py`           | `Theme` dataclass                                                                                                                     |
| `legend.py`          | `render_legend`, `compute_legend_dimensions`                                                                                          |
| `icons.py`           | `render_file_icon`, `render_files_icon`, `render_folder_icon`                                                                         |
| `driver.py`          | `get_driver_js` - the versioned `attachMetroMap` embed driver shared by the standalone page and the inline snippet                    |
| `font_embed.py`      | `embed_font` (inline an Inter subset as base64 `@font-face`) and `text_to_paths` (convert `<text>` to `<path>`) for font-portable SVG |
| `ns.py`              | `ns`, `class_prefix_context`, `adaptive_logo_mask_ids` - SVG class-namespace helpers shared across render modules                     |
| `path_geometry.py`   | render-time path geometry derived from the frozen route decisions                                                                     |
| `section_header.py`  | `resolve_section_header_placement` - keeps a section's number badge and title clear of routes without moving a route                  |
| `constants.py`       | render magic numbers (canvas padding, legend sizing, animation params, debug overlay). Theme-dependent values remain in `style.py`    |
