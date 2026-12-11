# Mindmap app: how to work

You build a mindmap web app (Vite + TypeScript + plain DOM/SVG, no UI framework).
`SPEC.md` is the only checklist. Each line is one item:
`- [ ] M4.6 <what to build> | test: <command>`

## Loop: exactly one item per task

1. Find your item: `grep` SPEC.md for `^- \[ \]` with max_results 1. That line is your item.
   Read SPEC.md only through this grep. If there is no match, call finish_task "SPEC complete".
2. Build what the item says, nothing more. Read only the files you need.
3. Write the item's test in the file its `test:` command names. Each test name starts with the item ID,
   e.g. `test("M4.6 drag moves node", ...)`. The test checks every rule written in the item.
4. Run the item's `test:` command exactly as written. Fix code until it passes.
5. Mark the item: in SPEC.md replace `- [ ] M4.6` with `- [x] M4.6` (replace_in_file). Leave the rest of the line as is.
6. finish_task "M4.6 done".

If you are stuck after real effort, replace `- [ ] M4.6` with `- [!] M4.6`. Append ` BLOCKED: <one-line reason>`
to the end of that line. Then call finish_task. The runner re-runs your test command. If it fails, the runner changes `[x]` back to `[ ]`.

## Rules

- Keep every test file of earlier items as it is. Fix code, not old tests.
- `e2e/invariant.spec.ts` is the one shared test: when an item says "Invariant:", add that action to it.
- Use only the packages already in package.json (they are installed).
- Playwright starts the dev server itself. Run tests only with the `test:` command (or `npm run test:unit`).
- Keep files under 300 lines; split by feature into `src/ui/*.ts`.

## Node positions (most important rule)

A node's `x`/`y` change only by: dragging it, arrow-key nudge, "Tidy layout", undo/redo, paste/import.
Rendering, selecting, renaming, styling, collapsing, zooming, panning, settings, autosave and reload keep
every `x`/`y` exactly as it was. Render from the stored `x`/`y`; compute positions only when an action asks.

## Files

- `src/model.ts` data types + model functions. `src/xml.ts` exportXML/importXML. `src/json.ts` toJSON/fromJSON.
- `src/app.ts` `startApp()`: builds the UI, holds the one map object, sets `window.mindmap`. `src/main.ts` calls it.
- `src/render.ts` SVG drawing. `src/ui/*.ts` toolbar, inspector, settings, input handlers. `src/style.css`.
- `test/*.test.ts` unit tests (Vitest, happy-dom). `test/fixtures.ts` holds INITIAL_XML and FIXTURE_XML.
- `e2e/*.spec.ts` browser tests (Playwright). Use helpers from `e2e/helpers.ts`: openApp, getXML,
  node, nodeAttrs, edgeAttrs, viewAttrs, nodeIds, edgeIds, dragBy, center, and FIXTURE_XML/INITIAL_XML.

## Data model (src/model.ts)

Field names equal XML attribute names. Model functions change the map in place.
```ts
type MindMap = { settings: Settings; view: View; defaults: { node: NodeStyle; edge: EdgeStyle };
                 nodes: MapNode[]; edges: MapEdge[] }        // arrays keep insertion order
type Settings = { theme: "light"|"dark"; preset: "default"|"ocean"|"forest"|"sunset";
                  background: "none"|"dots"|"grid"; grid: number; snap: boolean }
type View = { x: number; y: number; zoom: number }           // world point at canvas centre
type NodeStyle = { shape: "rect"|"rounded"|"ellipse"|"pill"|"diamond"; w: number; h: number;
  fill: string; textColor: string; borderColor: string; borderWidth: number; fontSize: number;
  bold: boolean; italic: boolean }
type MapNode = NodeStyle & { id: string; x: number; y: number; collapsed: boolean; text: string; note: string }
type EdgeStyle = { color: string; width: number; dash: "solid"|"dashed"|"dotted";
  curve: "straight"|"curved"|"elbow"; arrowStart: boolean; arrowEnd: boolean }
type MapEdge = EdgeStyle & { id: string; from: string; to: string; kind: "child"|"link"; label: string }
```
- Node `x`,`y` is the node centre in world units. Ids: `n<k>`/`e<k>`, k = highest existing k + 1 (start 1).
- A child edge (`kind="child"`) makes `to` a child of `from`. A node has at most one incoming child edge.
  A root is a node without an incoming child edge; a map can have many roots. Link edges join any two nodes.
- Colors are lowercase `#rrggbb`.

## Screen coordinates

Canvas size `cw`×`ch`. Screen point of world `(x,y)`: `sx = (x - view.x) * zoom + cw/2`,
`sy = (y - view.y) * zoom + ch/2`. Draw everything inside `<g data-testid="viewport"
transform="translate(cw/2 - view.x*zoom, ch/2 - view.y*zoom) scale(zoom)">`.

## XML format (exact)

`exportXML(importXML(x)) === x` for any x that exportXML produced. Rules:
- 2-space indent, `\n` line ends, final `\n`. Attributes in the order shown. Every attribute always written.
- Numbers: round to 2 decimals, no trailing zeros (`10.456`→`10.46`, `2.50`→`2.5`, `-0`→`0`).
  Booleans `true`/`false`.
- Escape `&` `<` `>` in text, and also `"` in attributes. Newlines in `<text>`/`<note>`/`<label>` stay as `\n`.
- Empty `<note></note>` / `<label></label>` / `<edges></edges>` stay on one line.

Initial map (exact output of exportXML on a fresh app):
```xml
<?xml version="1.0" encoding="UTF-8"?>
<mindmap version="1" theme="light" preset="default" background="dots" grid="20" snap="false">
  <view x="0" y="0" zoom="1"/>
  <defaults>
    <node shape="rounded" w="160" h="48" fill="#ffffff" textColor="#1e293b" borderColor="#6366f1" borderWidth="2" fontSize="16" bold="false" italic="false"/>
    <edge color="#94a3b8" width="2" dash="solid" curve="curved" arrowStart="false" arrowEnd="false"/>
  </defaults>
  <nodes>
    <node id="n1" x="0" y="0" collapsed="false" shape="rounded" w="160" h="48" fill="#ffffff" textColor="#1e293b" borderColor="#6366f1" borderWidth="2" fontSize="16" bold="false" italic="false">
      <text>Central idea</text>
      <note></note>
    </node>
  </nodes>
  <edges></edges>
</mindmap>
```
An edge is written inside `<edges>` like this (4-space indent, then 6 for `<label>`):
```xml
    <edge id="e1" from="n1" to="n2" kind="child" color="#94a3b8" width="2" dash="solid" curve="curved" arrowStart="false" arrowEnd="false">
      <label></label>
    </edge>
```

## UI hooks for tests

- `window.mindmap = { exportXML(): string, importXML(xml: string): void }`. importXML throws on bad input
  and keeps the map; on success it replaces the map, clears selection and clears undo/redo history.
- Every element named in SPEC.md carries that `data-testid`. Nodes and edges also carry `data-id="<id>"`.
- Selected nodes and edges carry `data-selected="true"`; others carry no `data-selected`.
- The UI shows only the map's current state: after any change, re-render from the map.
