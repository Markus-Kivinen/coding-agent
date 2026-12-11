import { expect, type Locator, type Page } from "@playwright/test";

export { FIXTURE_XML, INITIAL_XML } from "../test/fixtures";

type Attrs = Record<string, string>;

/** Opens the app on empty storage; optionally imports `xml`. */
export async function openApp(page: Page, xml?: string): Promise<void> {
  await page.goto("/");
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await page.waitForFunction(() => Boolean((window as any).mindmap));
  if (xml) await page.evaluate((x) => (window as any).mindmap.importXML(x), xml);
}

export async function getXML(page: Page): Promise<string> {
  return page.evaluate(() => (window as any).mindmap.exportXML());
}

async function readXML(page: Page, selector: string): Promise<Attrs[]> {
  return page.evaluate((sel) => {
    const doc = new DOMParser().parseFromString((window as any).mindmap.exportXML(), "application/xml");
    return Array.from(doc.querySelectorAll(sel)).map((el) => {
      const out: Record<string, string> = {};
      for (const a of Array.from(el.attributes)) out[a.name] = a.value;
      for (const child of Array.from(el.children)) out[child.tagName] = child.textContent ?? "";
      return out;
    });
  }, selector);
}

/** Attributes of node `id` from exportXML, plus `text` and `note`. */
export async function nodeAttrs(page: Page, id: string): Promise<Attrs> {
  const [n] = await readXML(page, `nodes > node[id="${id}"]`);
  expect(n, `node ${id} in XML`).toBeTruthy();
  return n;
}

/** Attributes of edge `id` from exportXML, plus `label`. */
export async function edgeAttrs(page: Page, id: string): Promise<Attrs> {
  const [e] = await readXML(page, `edges > edge[id="${id}"]`);
  expect(e, `edge ${id} in XML`).toBeTruthy();
  return e;
}

export async function viewAttrs(page: Page): Promise<Attrs> {
  return (await readXML(page, "mindmap > view"))[0];
}

export async function nodeIds(page: Page): Promise<string[]> {
  return (await readXML(page, "nodes > node")).map((n) => n.id);
}

export async function edgeIds(page: Page): Promise<string[]> {
  return (await readXML(page, "edges > edge")).map((e) => e.id);
}

/** Screen centre of a locator's bounding box. */
export async function center(locator: Locator): Promise<{ x: number; y: number }> {
  const box = await locator.boundingBox();
  expect(box, "element is visible").toBeTruthy();
  return { x: box!.x + box!.width / 2, y: box!.y + box!.height / 2 };
}

/** Presses the mouse on the locator's centre, moves by (dx, dy) in steps, releases. */
export async function dragBy(page: Page, locator: Locator, dx: number, dy: number): Promise<void> {
  const start = await center(locator);
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(start.x + dx, start.y + dy, { steps: 8 });
  await page.mouse.up();
}

/** Locator of node `id` on the canvas. */
export function node(page: Page, id: string): Locator {
  return page.locator(`[data-testid="node"][data-id="${id}"]`);
}
