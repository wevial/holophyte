import { expect, test } from "@playwright/test";

test("in Lotus light the Haze smoke, laid over the theme's ground, has no pixel greyed more than 10 levels below it", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("holophyte.theme", "light");
    localStorage.setItem("holophyte.next.motion", "off");
    const getContext = HTMLCanvasElement.prototype.getContext as (kind: string, attributes?: object) => RenderingContext | null;
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, kind: string, attributes?: object) {
      return getContext.call(this, kind, kind === "webgl2" ? { ...attributes, preserveDrawingBuffer: true } : attributes);
    } as typeof HTMLCanvasElement.prototype.getContext;
  });
  await page.goto("/");
  const canvas = page.locator("[data-haze] canvas");
  await expect(canvas).toBeVisible();
  const { tinted, greyed } = await canvas.evaluate((node: HTMLCanvasElement) => {
    const page2d = Object.assign(document.createElement("canvas"), { width: node.width, height: node.height }).getContext("2d")!;
    page2d.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--haze-ground").trim();
    page2d.fillRect(0, 0, node.width, node.height);
    const [r, g, b] = page2d.getImageData(0, 0, 1, 1).data;
    page2d.drawImage(node, 0, 0);
    const { data } = page2d.getImageData(0, 0, node.width, node.height);
    let tinted = 0;
    let greyed = 0;
    for (let at = 0; at < data.length; at += 4) {
      const darker = [r! - data[at]!, g! - data[at + 1]!, b! - data[at + 2]!];
      tinted = Math.max(tinted, ...darker.map(Math.abs));
      greyed = Math.max(greyed, Math.min(...darker));
    }
    return { tinted, greyed };
  });
  expect(tinted, "the most any channel differs from the ground").toBeGreaterThan(10);
  expect(greyed, "the most a pixel is darker than the ground in every channel").toBeLessThanOrEqual(10);
});
