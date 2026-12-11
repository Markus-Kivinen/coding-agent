import { expect, test } from "vitest";

test("sample unit test runs in happy-dom", () => {
  const div = document.createElement("div");
  div.textContent = "ok";
  expect(div.textContent).toBe("ok");
});
