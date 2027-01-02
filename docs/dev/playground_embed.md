---
title: "Embedding the playground"
description: How another site serves the playground's map editor in an iframe and exchanges maps with it.
sidebar:
  order: 12
---

Another web app can show the playground's map editor in its own page.
The app owns the map: it sends one to edit, saves every change, and keeps the undo history.
The embedded editor shows the map and its edit tools only, and stores nothing in the browser.

## Build the folder

```bash frame="terminal"
node website/scripts/build-embed.mjs path/to/folder
```

The folder needs two more files from the embedding site:

| File           | Content                                                                                              |
| -------------- | ---------------------------------------------------------------------------------------------------- |
| `runtime.json` | `pyodide`, the URL of a folder with Pyodide's module build, and `wheels`, the URLs of every wheel    |
| `host.css`     | The site's own styles, loaded last. Set the `--pg-*` custom properties on `.nfm-playground` to theme |

URLs in `runtime.json` are relative to `worker.js`.
Nothing is resolved at run time, so `wheels` lists nf-metro and all it imports: `lark`, `drawsvg`, `networkx`, `pillow` and `pyyaml`.
Use the builds of `pillow` and `pyyaml` that belong to the Pyodide version.

Serve the folder from the same origin as the page around it.
The editor ignores messages from any other origin.
Its page carries a Content Security Policy that allows only that origin, so `host.css` can't load fonts or images from elsewhere.

## Messages

Each message is an object with a `type`, sent with `postMessage`.
The header of `website/public/playground/embed.js` lists every field.

| From the host | Meaning                                                                                            |
| ------------- | -------------------------------------------------------------------------------------------------- |
| `load`        | Show this map. `files` gives logo images as data URIs, and `readOnly` turns off editing            |
| `edit`        | Change the source: add or delete a station, link it to a process or unlink it, or ignore a process |
| `select`      | Select a station                                                                                   |
| `theme`       | `light` or `dark`                                                                                  |

| To the host    | Meaning                                                                                 |
| -------------- | --------------------------------------------------------------------------------------- |
| `ready`        | The editor can take messages                                                            |
| `busy`         | `true` while a change is being made, `false` once its `change` is sent or there is none |
| `change`       | The user or an `edit` changed the map. `source` is the whole file, hand edits included  |
| `drawing`      | What a source draws as SVG, or the error                                                |
| `undo`, `redo` | The user pressed the keys in the editor. Any change made before comes first             |
| `failed`       | The renderer could not start, and why                                                   |

Messages take effect in the order they are sent: one sent after a `load` waits for that map, so an `edit` applies to it.
A `load` drops whatever is unfinished on the map it replaces: a drag, typing, an open dialog, and any change not yet sent, an `edit`'s included.
In Select mode, a selected station or section that the new map has stays selected once that map is drawn.
`change`, `drawing` and `busy` carry `load`, the number of the `load` they belong to, counting from 1.
A message numbered lower than the latest `load` sent crossed it on the way: ignore it, or file it under the earlier map.
Every `load` is answered by a `busy` carrying its number.

Send `load` only when the file differs from what the editor last sent, rather than echoing each `change` back: a `load` drops what the user is doing.
To keep a change that is being made, wait for `busy` to be `false` before sending `load`.

A `drawing` follows a `load`, a `change`, and an `edit` that changes nothing; messages in quick succession can share one.
Opening a map never sends a `change`.
Removing the iframe while it is busy loses the change being made, so wait for `busy` to be `false` first.
When the host undoes a change, it sends the earlier file with `load`, along with the `files` it needs.

## What changes a map

An `edit` is applied whole or not at all.
A list holding an unknown operation, a missing or multi-line value, or an unknown section is ignored, and nothing is sent back.

Dropping a file on a map that can be edited replaces the whole file, as one `change`.
A read-only map takes no file, and sends no `undo` or `redo`.

A file holds one line of hand edits.
If that line can't be read, each `change` carries it as it came for as long as there are no new hand edits.
A hand edit made in the editor takes its place, and the host's history keeps the earlier file.
