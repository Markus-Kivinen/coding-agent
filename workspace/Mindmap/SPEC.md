# SPEC: Mindmap app checklist (follow AGENTS.md)

## M0 Scaffold
- [ ] M0.1 Check the scaffold. Run the test command: both sample tests must pass. If they pass, change nothing. | test: npm test

## M1 Model (src/model.ts, unit tests)
- [ ] M1.1 Export `createInitialMap(): MindMap`. It returns exactly the initial map in AGENTS.md: settings, view 0/0/1, built-in defaults, node n1 "Central idea" at 0,0 with the default style, and no edges. | test: npx vitest run test/M1.1.test.ts
- [ ] M1.2 Export `addNode(map, {x, y, text, parentId?}): string`. It returns the new id (next `n<k>`). The new node copies `map.defaults.node`, with collapsed false and note "". If parentId is given, also add a child edge from the parent: next `e<k>`, copy of `map.defaults.edge`, label "". | test: npx vitest run test/M1.2.test.ts
- [ ] M1.3 Export `addEdge(map, from, to): string | null`. It adds a link edge with the default edge style and returns its id. It returns null and adds nothing if from === to, if a node id does not exist, or if an edge with the same from and to exists. | test: npx vitest run test/M1.3.test.ts
- [ ] M1.4 Export `deleteNodes(map, ids)`. It deletes those nodes and all their descendants (through child edges). It also deletes every edge that touches a deleted node. | test: npx vitest run test/M1.4.test.ts
- [ ] M1.5 Export `deleteEdge(map, id)`. Export `roots(map): MapNode[]`: the nodes without an incoming child edge, in insertion order. Export `children(map, id): MapNode[]`: the targets of the node's child edges, in edge order. | test: npx vitest run test/M1.5.test.ts
- [ ] M1.6 Export `updateNode(map, id, patch)` and `updateEdge(map, id, patch)`. They ignore invalid values. A color must match /^#[0-9a-f]{6}$/. An enum must be a listed value. Clamp numbers: w 60-600, h 30-400, borderWidth 0-10, fontSize 8-72, edge width 1-10. | test: npx vitest run test/M1.6.test.ts

## M2 XML and JSON (unit tests)
- [ ] M2.1 Export `exportXML(map): string` from src/xml.ts. exportXML(createInitialMap()) must equal INITIAL_XML from test/fixtures.ts. | test: npx vitest run test/M2.1.test.ts
- [ ] M2.2 exportXML number and boolean format: x 10.456 gives "10.46", 2.5 gives "2.5", -0 gives "0", collapsed true gives "true". Write the attributes in the AGENTS.md order. | test: npx vitest run test/M2.2.test.ts
- [ ] M2.3 Escaping. Export a node with text `a & <b> "c"` and a two-line note. The XML must be escaped. Import must give back the same text and note. | test: npx vitest run test/M2.3.test.ts
- [ ] M2.4 Export `importXML(xml): MindMap` from src/xml.ts. Use DOMParser. exportXML(importXML(FIXTURE_XML)) must equal FIXTURE_XML. | test: npx vitest run test/M2.4.test.ts
- [ ] M2.5 importXML throws an Error for each of these: malformed XML, a root element that is not `mindmap`, a duplicate id, an edge from or to a node that does not exist, a node with two incoming child edges. | test: npx vitest run test/M2.5.test.ts
- [ ] M2.6 Missing values in importXML. If a node has no style attribute, use the value from `<defaults>`. If `<defaults>` or a settings attribute is missing, use the built-in value. | test: npx vitest run test/M2.6.test.ts
- [ ] M2.7 Make src/json.ts. `toJSON(map): string` returns JSON.stringify of the MindMap object with 2-space indent. `fromJSON(text): MindMap` validates like importXML and throws on bad input. exportXML(fromJSON(toJSON(importXML(FIXTURE_XML)))) must equal FIXTURE_XML. | test: npx vitest run test/M2.7.test.ts

## M3 App shell and rendering (e2e)
- [ ] M3.1 `startApp()` sets `window.mindmap` = {exportXML, importXML}. A fresh page exports INITIAL_XML. importXML(FIXTURE_XML) followed by exportXML returns FIXTURE_XML. importXML of bad XML throws and keeps the current map. | test: npx playwright test e2e/M3.1.spec.ts
- [ ] M3.2 Layout at 1280x800. `toolbar` goes across the top (height 44-64). `inspector` panel goes on the right (width 280-320). `statusbar` goes at the bottom (height 24-36). The svg `canvas` fills the remaining area. No two of these areas overlap. | test: npx playwright test e2e/M3.2.spec.ts
- [ ] M3.3 Draw each node inside `viewport` as `<g data-testid="node" data-id transform="translate(x,y)">`. The group holds the shape, centred on 0,0, and `<text data-testid="node-label">`. On screen, the centre of each node box must match the AGENTS.md formula within 1px. | test: npx playwright test e2e/M3.3.spec.ts
- [ ] M3.4 Draw each edge as `<path data-testid="edge" data-id>`, below all nodes. The path starts and ends where the centre-to-centre line meets each node box. If the label is not empty, show it as `edge-label` text at the midpoint. | test: npx playwright test e2e/M3.4.spec.ts
- [ ] M3.5 `statusbar` shows `status-zoom` (Math.round(zoom*100)+"%", for example "100%") and `status-counts` ("Nodes: 3 · Edges: 2" for FIXTURE_XML). Update both after every change. | test: npx playwright test e2e/M3.5.spec.ts
- [ ] M3.6 Look. :root defines the CSS variables --bg --panel --text --muted --accent --border --radius --shadow. body uses the system-ui font. Each toolbar button has an icon or a label, and a non-empty `title` tooltip. Buttons change style on hover. | test: npx playwright test e2e/M3.6.spec.ts

## M4 Nodes (e2e)
- [ ] M4.1 Selection. Click a node: only that node has data-selected="true". Shift+click a node: it toggles in or out of the selection. Click empty canvas: no node is selected. | test: npx playwright test e2e/M4.1.spec.ts
- [ ] M4.2 Add child. With one node selected, `btn-add-child` or Tab adds a child at x = parent.x + 220, y = parent.y + 70 × (number of children before the add). Its text is "New node". The new node becomes the only selected node. With no selection, the button is disabled. | test: npx playwright test e2e/M4.2.spec.ts
- [ ] M4.3 Add sibling. With one node selected, `btn-add-sibling` or Enter adds a node at x = selected.x, y = selected.y + 70. It is a child of the selected node's parent. If the selected node is a root, the new node is a new root. The new node becomes selected. | test: npx playwright test e2e/M4.3.spec.ts
- [ ] M4.4 Add root. `btn-add-root` adds a node with no edges at x = view.x, y = view.y, with text "New idea". The new node becomes selected. | test: npx playwright test e2e/M4.4.spec.ts
- [ ] M4.5 Delete. `btn-delete`, Delete or Backspace deletes the selected nodes like deleteNodes: the subtree and all touching edges. | test: npx playwright test e2e/M4.5.spec.ts
- [ ] M4.6 Drag. Drag a node with the pointer by (dx,dy) screen px: its x/y change by exactly (dx/zoom, dy/zoom). Its edges follow it. A drag that starts on a node never pans. | test: npx playwright test e2e/M4.6.spec.ts
- [ ] M4.7 Multi-drag. If several nodes are selected, dragging one of them moves all selected nodes by the same delta. Unselected nodes keep x/y. | test: npx playwright test e2e/M4.7.spec.ts
- [ ] M4.8 Box select. Shift+drag on empty canvas shows `selection-box`. On release, select exactly the nodes whose centre is inside the box. | test: npx playwright test e2e/M4.8.spec.ts
- [ ] M4.9 Rename. Double-click a node, or push F2, to open `rename-input` above the node. The input has focus and all its text is selected. Enter or blur saves the text. Escape cancels. If the new text is empty, keep the old text. | test: npx playwright test e2e/M4.9.spec.ts
- [ ] M4.10 Make `e2e/invariant.spec.ts` with the test "invariant positions". Import FIXTURE_XML and store every node x/y. Then select, deselect, Shift+click, rename n1, add a child to n3, add a root and delete that root. Every original node must keep its exact x/y. | test: npx playwright test e2e/invariant.spec.ts

## M5 Edges (e2e)
- [ ] M5.1 Connect. Each node has a `node-handle` circle on its right side. The handle is visible on hover or when the node is selected. Drag from the handle: `edge-preview` shows. Drop on another node: add a link edge from → to. Drop on empty canvas or on the same node: add nothing. | test: npx playwright test e2e/M5.1.spec.ts
- [ ] M5.2 Each edge has a transparent `edge-hit` path on top of it (stroke-width 12, same data-id). Click it to select the edge: the `edge` path gets data-selected="true". Delete deletes the selected edge. | test: npx playwright test e2e/M5.2.spec.ts
- [ ] M5.3 Edge label. Double-click an `edge-hit` to open `rename-input` for the label. Enter saves it. The label shows as `edge-label`. | test: npx playwright test e2e/M5.3.spec.ts
- [ ] M5.4 Draw edge styles. stroke = color. stroke-width = width. stroke-dasharray is "8 4" for dashed, "2 4" for dotted, none for solid. For straight, d uses only M and L. For curved, d contains C. For elbow, d is M plus 3 axis-aligned L. arrowEnd sets marker-end and arrowStart sets marker-start. | test: npx playwright test e2e/M5.4.spec.ts

## M6 Canvas (e2e)
- [ ] M6.1 Pan. Drag empty canvas by (dx,dy): set view.x -= dx/zoom and view.y -= dy/zoom. Hold Space and drag: this pans, also over a node. Node x/y never change. Invariant: add a pan. | test: npx playwright test e2e/M6.1.spec.ts e2e/invariant.spec.ts
- [ ] M6.2 Zoom buttons. `btn-zoom-in` multiplies zoom by 1.25. `btn-zoom-out` divides zoom by 1.25. `btn-zoom-reset` sets zoom to 1. Clamp zoom to 0.25-4. view.x/y do not change. status-zoom updates. Invariant: add zoom in and zoom out. | test: npx playwright test e2e/M6.2.spec.ts e2e/invariant.spec.ts
- [ ] M6.3 Wheel zoom. Each wheel event multiplies zoom by 1.25 (deltaY < 0) or divides it by 1.25 (deltaY > 0). Zoom around the cursor: the world point under the cursor stays there within 1px. | test: npx playwright test e2e/M6.3.spec.ts
- [ ] M6.4 Fit. `btn-fit` sets view.x/y to the centre of the bounding box of all visible nodes. It sets zoom to the largest value ≤ 1 (minimum 0.25) that keeps every node 20px inside the canvas. | test: npx playwright test e2e/M6.4.spec.ts
- [ ] M6.5 View in XML. After pan and zoom, the exportXML `<view>` holds the new x/y/zoom. importXML restores the view, so nodes show at the same screen positions. | test: npx playwright test e2e/M6.5.spec.ts

## M7 Styling: inspector (e2e)
- [ ] M7.1 The `inspector` shows section `insp-node` when nodes are selected and `insp-edge` when one edge is selected. Otherwise it shows `insp-empty` with a hint. `inspector-toggle` collapses the panel, and the canvas becomes wider. | test: npx playwright test e2e/M7.1.spec.ts
- [ ] M7.2 `insp-text` (textarea) edits the text. Each line of text shows as its own tspan. `insp-note` (textarea) edits the note. A node with a note shows `node-note-icon` with the note as its `<title>`. | test: npx playwright test e2e/M7.2.spec.ts
- [ ] M7.3 Colors. `insp-fill`, `insp-text-color` and `insp-border-color` (input type=color) set fill, textColor and borderColor. The shape fill, the shape stroke and the label fill show these colors. Also add 8 `swatch` buttons; each sets fill. Invariant: add a fill change. | test: npx playwright test e2e/M7.3.spec.ts e2e/invariant.spec.ts
- [ ] M7.4 `insp-border-width` and `insp-font-size` (number inputs), `insp-bold` and `insp-italic` (checkboxes) set their fields. Show them as stroke-width, font-size, font-weight 700 and font-style italic. | test: npx playwright test e2e/M7.4.spec.ts
- [ ] M7.5 `insp-shape` select. rect: rect with rx 0. rounded: rect with rx 10. pill: rect with rx = h/2. ellipse: ellipse. diamond: polygon with 4 points. Each shape has size w×h. | test: npx playwright test e2e/M7.5.spec.ts
- [ ] M7.6 `insp-width` and `insp-height` set w and h (clamped as in M1.6). The shape on screen has the same size. | test: npx playwright test e2e/M7.6.spec.ts
- [ ] M7.7 If several nodes are selected, each inspector change applies to all selected nodes. | test: npx playwright test e2e/M7.7.spec.ts
- [ ] M7.8 Edge inspector. `insp-edge-color`, `insp-edge-width`, `insp-edge-dash` and `insp-edge-curve` (selects), `insp-arrow-start` and `insp-arrow-end` (checkboxes), and `insp-edge-label` (input) set the fields of the selected edge. | test: npx playwright test e2e/M7.8.spec.ts

## M8 Editing (e2e)
- [ ] M8.1 Undo/redo with `btn-undo`/`btn-redo`, Ctrl+Z, Ctrl+Shift+Z and Ctrl+Y. Each map change is one step; a full drag is one step. View changes are not steps. A new change clears redo. A button is disabled when it has nothing to do. Undo restores the map and keeps the current view. | test: npx playwright test e2e/M8.1.spec.ts
- [ ] M8.2 Undo restores the exact previous XML (ignore `<view>`) after each of these: add child, delete, rename, fill change, connect, edge delete, label edit. | test: npx playwright test e2e/M8.2.spec.ts
- [ ] M8.3 Copy/paste. Ctrl+C copies the selected nodes and the edges between them. Each Ctrl+V adds copies with new ids, offset by 40 × (number of pastes since the copy) in x and y. The pasted nodes become selected. Invariant: add copy and paste. | test: npx playwright test e2e/M8.3.spec.ts e2e/invariant.spec.ts
- [ ] M8.4 Duplicate. `btn-duplicate` or Ctrl+D pastes a copy of the selection, offset by 40,40, as one undo step. | test: npx playwright test e2e/M8.4.spec.ts
- [ ] M8.5 Collapse. A node with children shows a `node-collapse` toggle. Click it: set collapsed="true", hide all child-edge descendants and their edges, and show `node-badge` with the number of hidden nodes. Click it again to expand. Hidden nodes keep x/y. Invariant: add collapse and expand. | test: npx playwright test e2e/M8.5.spec.ts e2e/invariant.spec.ts
- [ ] M8.6 Keys. Arrow keys move the selected nodes 1px; Shift+arrow keys move them 10px. Ctrl+A selects all nodes. Escape clears the selection. Ignore all shortcuts while the user types in an input or textarea. | test: npx playwright test e2e/M8.6.spec.ts
- [ ] M8.7 Search with `search-input`; Ctrl+F focuses it. Nodes whose text contains the query (case-insensitive) get data-match="true"; the others get data-match="false". An empty query removes data-match. Enter selects the next match and centres the view on it. | test: npx playwright test e2e/M8.7.spec.ts
- [ ] M8.8 Context menu. Right-click a node to open `context-menu` with `ctx-add-child`, `ctx-rename`, `ctx-duplicate`, `ctx-collapse` and `ctx-delete`. Right-click empty canvas to show `ctx-add-root`; it adds a root at the clicked world point. Escape or a click outside closes the menu. | test: npx playwright test e2e/M8.8.spec.ts
- [ ] M8.9 Help. `btn-help` toggles `help-panel`. The panel lists the shortcuts Tab, Enter, Delete, F2, Ctrl+Z, Ctrl+Y, Ctrl+C, Ctrl+V, Ctrl+D, Ctrl+A, Ctrl+F. | test: npx playwright test e2e/M8.9.spec.ts

## M9 Customization (e2e)
- [ ] M9.1 `btn-settings` toggles `settings-panel`. The panel holds all controls of M9. | test: npx playwright test e2e/M9.1.spec.ts
- [ ] M9.2 Theme. `set-theme` (select: light/dark) sets settings.theme and `<html data-theme>`. Dark changes the computed --bg, --panel and --text. Invariant: add a theme change. | test: npx playwright test e2e/M9.2.spec.ts e2e/invariant.spec.ts
- [ ] M9.3 Background. `set-background` (select: none/dots/grid) sets settings.background and the canvas data-background. For dots and grid, fill the canvas from `<pattern data-testid="bg-pattern">` with width = height = grid×zoom; its x/y follow the pan. For none, show no bg-pattern. `set-grid` (number input, 10-100) sets settings.grid. | test: npx playwright test e2e/M9.3.spec.ts
- [ ] M9.4 Snap. `set-snap` (checkbox) sets settings.snap. When snap is on, round the x/y of a dropped node to the nearest multiple of grid. Snap does not change nudges or other nodes. | test: npx playwright test e2e/M9.4.spec.ts
- [ ] M9.5 Presets. `set-preset` (select) sets settings.preset, the defaults node fill/textColor/borderColor and the defaults edge color: default #ffffff/#1e293b/#6366f1/#94a3b8, ocean #e0f2fe/#0c4a6e/#0284c7/#38bdf8, forest #dcfce7/#14532d/#16a34a/#4ade80, sunset #ffedd5/#7c2d12/#ea580c/#fb923c. New nodes use these values. Existing nodes keep their values. | test: npx playwright test e2e/M9.5.spec.ts
- [ ] M9.6 `btn-apply-all` sets the style of every node to defaults.node and the style of every edge to defaults.edge, as one undo step. | test: npx playwright test e2e/M9.6.spec.ts
- [ ] M9.7 `btn-set-default` (node inspector) copies the style of the selected node into defaults.node. `btn-set-edge-default` (edge inspector) copies the style of the selected edge into defaults.edge. | test: npx playwright test e2e/M9.7.spec.ts

## M10 Minimap (e2e)
- [ ] M10.1 `minimap` (bottom-right of the canvas) shows one `minimap-node` rect for each visible node and one `minimap-viewport` rect for the visible area. Both update on change, pan and zoom. `btn-minimap` toggles the minimap. | test: npx playwright test e2e/M10.1.spec.ts
- [ ] M10.2 A click on the minimap sets view.x/y to the world point under the click. | test: npx playwright test e2e/M10.2.spec.ts

## M11 Persistence and files (e2e)
- [ ] M11.1 Autosave. Within 1 s of any change (map, view or settings), localStorage "mindmap.v2" holds exportXML(). A reload restores the exact same XML. Invariant: add a reload. | test: npx playwright test e2e/M11.1.spec.ts e2e/invariant.spec.ts
- [ ] M11.2 If localStorage "mindmap.v2" holds bad data, start with the initial map and show a `toast` with an error message. A toast hides after 4 s. | test: npx playwright test e2e/M11.2.spec.ts
- [ ] M11.3 `btn-export-xml` downloads "mindmap.xml". Its content equals exportXML(). | test: npx playwright test e2e/M11.3.spec.ts
- [ ] M11.4 `btn-import` opens the file input `input-import` (.xml, .json). A valid file replaces the map, as one undo step. An invalid file shows an error `toast` and keeps the map. | test: npx playwright test e2e/M11.4.spec.ts
- [ ] M11.5 `btn-export-json` downloads "mindmap.json" (toJSON). Importing that file gives the same exportXML(). | test: npx playwright test e2e/M11.5.spec.ts
- [ ] M11.6 `btn-export-svg` downloads "mindmap.svg". It is a standalone svg with the text of every visible node. It has no handles, no selection and no minimap. | test: npx playwright test e2e/M11.6.spec.ts
- [ ] M11.7 `btn-export-png` downloads "mindmap.png": the SVG drawn on a canvas. The bytes start with the PNG signature. The size is more than 1000 bytes. | test: npx playwright test e2e/M11.7.spec.ts
- [ ] M11.8 `btn-new` replaces the map with the initial map, as one undo step. | test: npx playwright test e2e/M11.8.spec.ts

## M12 Tidy layout (e2e, only on request)
- [ ] M12.1 `btn-tidy` arranges trees again. Each root keeps x/y. A child goes at parent.x + 220. Each leaf takes one 70px slot. A node's children stack top to bottom in edge order, centred on the parent's y by slot count. A collapsed node counts as a leaf; its hidden descendants keep x/y. If nodes are selected, change only their trees; else change all trees. Ignore link edges. | test: npx playwright test e2e/M12.1.spec.ts
- [ ] M12.2 One undo after tidy restores every previous x/y. Nothing else runs tidy: import, add and reload keep positions. Invariant: add an import of the same XML. | test: npx playwright test e2e/M12.2.spec.ts e2e/invariant.spec.ts
