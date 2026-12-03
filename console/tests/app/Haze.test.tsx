import { afterEach, beforeEach, expect, spyOn, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { applyTheme, THEME_KEY } from "../../src/lib/theme";
import * as caustics from "../../src/vendor/spectra/caustics";
import * as haze from "../../src/vendor/spectra/haze";
import * as hyphae from "../../src/vendor/spectra/hyphae";
import * as lava from "../../src/vendor/spectra/lava";
import * as plume from "../../src/vendor/spectra/plume";
import * as ribbons from "../../src/vendor/spectra/ribbons";
import type { Status } from "../../src/lib/types";
import { fakeDeps, NO_ATTENTION, settle, stubFetch } from "../harness";

const ORIGIN = "http://writer-host:7710";
const status = await Bun.file(new URL("../../../tests/fixtures/serve/status.json", import.meta.url)).json() as Status;

/** Each draw to the canvas, as the viewport it covered. */
let canvasDraws: [number, number][] = [];
/** Every drawArrays call, offscreen passes included. */
let drawCalls = 0;
let drawCallsAtCanvasDraw: number[] = [];
let lastReveal: number | undefined;

/** A WebGL2 context that grants float targets, compiles every shader, links every program and records draws and uReveal. */
function grantingGl(canvas: HTMLCanvasElement) {
  let framebuffer: unknown = null;
  let viewport: [number, number] = [0, 0];
  return new Proxy({}, {
    get: (_, name) => {
      if (typeof name === "string" && /^[A-Z_0-9]+$/.test(name)) return name;
      if (name === "drawingBufferWidth") return canvas.width;
      if (name === "drawingBufferHeight") return canvas.height;
      if (name === "getProgramParameter") return (_program: unknown, pname: string) => (pname === "ACTIVE_UNIFORMS" ? 1 : true);
      if (name === "getActiveUniform") return () => ({ name: "uReveal" });
      if (name === "getUniformLocation") return (_program: unknown, uniform: string) => uniform;
      if (name === "uniform1f") return (location: unknown, value: number) => { if (location === "uReveal") lastReveal = value; };
      if (name === "getShaderParameter") return () => true;
      if (name === "getExtension") return (extension: string) => (extension === "EXT_color_buffer_float" ? {} : null);
      if (name === "bindFramebuffer") return (_target: unknown, bound: unknown) => { framebuffer = bound; };
      if (name === "viewport") return (_x: number, _y: number, width: number, height: number) => { viewport = [width, height]; };
      if (name === "drawArrays") return () => { drawCalls += 1; if (framebuffer === null) { canvasDraws.push(viewport); drawCallsAtCanvasDraw.push(drawCalls); } };
      return () => ({});
    },
  });
}

let webgl2Asks = 0;
let contextAlpha: boolean | undefined;

beforeEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  webgl2Asks = 0;
  contextAlpha = undefined;
  canvasDraws = [];
  drawCalls = 0;
  drawCallsAtCanvasDraw = [];
  lastReveal = undefined;
  spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation((function (this: HTMLCanvasElement, kind: string, attributes?: WebGLContextAttributes) {
    if (kind !== "webgl2") return null;
    webgl2Asks += 1;
    contextAlpha = attributes?.alpha;
    return grantingGl(this);
  }) as typeof HTMLCanvasElement.prototype.getContext);
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  window.location.hash = "";
  document.documentElement.removeAttribute("data-theme");
  (HTMLCanvasElement.prototype.getContext as unknown as { mockRestore: () => void }).mockRestore();
});

async function mount() {
  window.location.hash = "#/";
  const fake = fakeDeps(stubFetch({ status, attention: NO_ATTENTION }));
  render(<QueryClientProvider client={consoleQueryClient()}><ConsoleApp base={ORIGIN} pollDeps={fake.deps} /></QueryClientProvider>);
  await act(settle);
  await act(settle);
}

const band = () => screen.getByRole("main").querySelector<HTMLElement>("[data-haze]")!;
const chooseTheme = (name: string) => fireEvent.click(within(screen.getByRole("group", { name: "Theme" })).getByRole("button", { name }));

test("a stored light theme mounts the vendored Haze on one canvas, asking WebGL2 for the alpha channel it draws over the page with", async () => {
  localStorage.setItem(THEME_KEY, "light");
  await mount();
  expect([webgl2Asks, contextAlpha, band().querySelectorAll("canvas").length, band().classList.contains("haze-fallback")]).toEqual([1, true, 1, false]);
});

/** Distinct light and dark haze tokens, since the tests run without the compiled stylesheet. */
const LIGHT = { ground: "#fbfaff", back: "#c8bff6", front: "#f3bddb" };
const DARK = { ground: "#0d0a15", back: "#4b3fc4", front: "#c77ee8" };
const TOKENS = `:root { --haze-ground: ${LIGHT.ground}; --haze-back: ${LIGHT.back}; --haze-front: ${LIGHT.front}; --accent: #5a4ebf; }
:root[data-theme="dark"] { --haze-ground: ${DARK.ground}; --haze-back: ${DARK.back}; --haze-front: ${DARK.front}; --accent: #b9a3ff; }`;

const EFFECTS = { haze, caustics, plume, ribbons, lava, hyphae };
type Given = { transparent?: boolean; palette?: string };

/** Replaces each vendored mount with one that records the options it was given, then throws when `throwing` or adds a canvas and records the live config it returned. */
function fakeMounts({ throwing = false } = {}) {
  const given: Record<string, Given[]> = {};
  const configs: Record<string, Given[]> = {};
  const tokens = document.createElement("style");
  tokens.textContent = TOKENS;
  document.head.appendChild(tokens);
  const spies = Object.entries(EFFECTS).map(([name, module]) => spyOn(module, "mount").mockImplementation(((container: HTMLElement, options: Given = {}) => {
    (given[name] ??= []).push({ ...options });
    if (throwing) throw new Error("no WebGL2");
    container.appendChild(document.createElement("canvas"));
    const config = { ...options };
    (configs[name] ??= []).push(config);
    return { config, destroy: () => container.querySelector("canvas")?.remove() };
  }) as never));
  return { given, configs, restore: () => { spies.forEach((spy) => spy.mockRestore()); tokens.remove(); } };
}

/** Stores the theme, picked effect and its settings, and stamps the theme on the document as the console's entry point does before it renders. */
function stored(theme: "light" | "dark", effect: string, settings: Record<string, number> = {}) {
  localStorage.setItem(THEME_KEY, theme);
  applyTheme(theme);
  localStorage.setItem("holophyte.next.effect", effect);
  localStorage.setItem("holophyte.effects", JSON.stringify({ [effect]: settings }));
}

const hasFallback = () => band().classList.contains("haze-fallback");

test("a stored light theme mounts Haze once, over the page, with a Theme palette of the light haze ground, back and front", async () => {
  const mounts = fakeMounts();
  try {
    stored("light", "haze");
    await mount();
    const [options] = mounts.given.haze!;
    expect([mounts.given.haze!.length, options!.transparent, hasFallback()]).toEqual([1, true, false]);
    expect(haze.PALETTES[options!.palette!]).toEqual([LIGHT.ground, LIGHT.back, LIGHT.front]);
  } finally {
    cleanup();
    mounts.restore();
  }
});

test("each of the six effects mounts over the page in a dark theme and in a light theme", async () => {
  const mounts = fakeMounts();
  try {
    const seen: unknown[][] = [];
    for (const theme of ["dark", "light"] as const) {
      for (const effect of Object.keys(EFFECTS)) {
        stored(theme, effect);
        await mount();
        seen.push([theme, effect, mounts.given[effect]?.at(-1)?.transparent]);
        cleanup();
        delete mounts.given[effect];
      }
    }
    expect(seen).toEqual(["dark", "light"].flatMap((theme) => Object.keys(EFFECTS).map((effect) => [theme, effect, true])));
  } finally {
    cleanup();
    mounts.restore();
  }
});

test("switching a dark page under Lava to light and back keeps its one mount and canvas, its live palette following each theme, and never shows the fallback", async () => {
  const mounts = fakeMounts();
  try {
    stored("dark", "lava");
    await mount();
    const canvas = band().querySelector("canvas");
    const livePalette = () => lava.PALETTES[mounts.configs.lava![0]!.palette as keyof typeof lava.PALETTES];
    const state = () => [livePalette(), hasFallback(), canvas !== null && band().contains(canvas)];
    const seen: unknown[][] = [state()];
    act(() => chooseTheme("Dawn"));
    seen.push(state());
    act(() => chooseTheme("Night"));
    seen.push(state());
    const colours = (theme: typeof LIGHT) => [theme.ground, theme.back, theme.front];
    expect(seen).toEqual([[colours(DARK), false, true], [colours(LIGHT), false, true], [colours(DARK), false, true]]);
    expect(mounts.given.lava).toHaveLength(1);
  } finally {
    cleanup();
    mounts.restore();
  }
});

test("a light theme whose Haze mount throws tries it once and shows the fallback gradient", async () => {
  const mounts = fakeMounts({ throwing: true });
  try {
    stored("light", "haze");
    await mount();
    expect([mounts.given.haze?.length, hasFallback(), band().querySelector("canvas")]).toEqual([1, true, null]);
  } finally {
    cleanup();
    mounts.restore();
  }
});

test("a light theme applies the picked effect's Fade 40 and Opacity 50 to the band", async () => {
  const mounts = fakeMounts();
  try {
    stored("light", "caustics", { fade: 40, opacity: 50 });
    await mount();
    expect([band().style.getPropertyValue("--haze-fade"), band().style.opacity]).toEqual(["40%", "0.5"]);
  } finally {
    cleanup();
    mounts.restore();
  }
});

/** Animation frames that run only when `runFrames` is called, and a ResizeObserver whose callbacks run only when `resizeAll` is. */
function heldFrames() {
  const frames: FrameRequestCallback[] = [];
  const observers = new Set<() => void>();
  const savedObserver = globalThis.ResizeObserver;
  globalThis.ResizeObserver = class {
    #fire: () => void;
    constructor(callback: ResizeObserverCallback) {
      this.#fire = () => callback([], this as unknown as ResizeObserver);
    }
    observe() {
      observers.add(this.#fire);
    }
    unobserve() {
      observers.delete(this.#fire);
    }
    disconnect() {
      observers.delete(this.#fire);
    }
  } as unknown as typeof ResizeObserver;
  let clock = performance.now();
  const raf = spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
  return {
    runFrames: (stepMs = 16) => {
      clock = Math.max(clock, performance.now()) + stepMs;
      frames.splice(0).forEach((callback) => callback(clock));
    },
    resizeAll: () => observers.forEach((fire) => fire()),
    restore: () => {
      globalThis.ResizeObserver = savedObserver;
      raf.mockRestore();
    },
  };
}

function sizeTo(canvas: HTMLCanvasElement, width: number, height: number) {
  Object.defineProperty(canvas, "clientWidth", { configurable: true, value: width });
  Object.defineProperty(canvas, "clientHeight", { configurable: true, value: height });
}

function countDraws(run: () => void): number {
  const before = drawCalls;
  run();
  return drawCalls - before;
}

function withLava<T>(motion: boolean, run: (ctx: { handle: lava.LavaHandle; canvas: HTMLCanvasElement; mountDraws: number; mountCanvasDrawAt: number[]; held: ReturnType<typeof heldFrames> }) => T): T {
  const held = heldFrames();
  const container = document.createElement("div");
  let handle: lava.LavaHandle | undefined;
  try {
    const before = drawCalls;
    const beforeCanvas = drawCallsAtCanvasDraw.length;
    lastReveal = undefined;
    handle = lava.mount(container, { motion });
    const mountCanvasDrawAt = drawCallsAtCanvasDraw.slice(beforeCanvas).map((at) => at - before);
    return run({ handle, canvas: container.querySelector("canvas")!, mountDraws: drawCalls - before, mountCanvasDrawAt, held });
  } finally {
    handle?.destroy();
    held.restore();
  }
}

const lavaAdvanceDraws = (seconds: number) => withLava(false, ({ handle }) => countDraws(() => handle.advance(seconds)));

const sum = (counts: number[]) => counts.reduce((total, count) => total + count, 0);

function warmUp(held: ReturnType<typeof heldFrames>) {
  const hiddenDraws: number[] = [];
  for (let frame = 0; frame < 30; frame += 1) {
    const draws = countDraws(() => held.runFrames(40));
    if (lastReveal !== 0) return hiddenDraws;
    hiddenDraws.push(draws);
  }
  return hiddenDraws;
}

test("a moving haze whose canvas changes size draws at the new size in the resize callback, before the next animation frame", () => {
  const held = heldFrames();
  const container = document.createElement("div");
  const drawing = haze.mount(container, { motion: true });
  try {
    const canvas = container.querySelector("canvas")!;
    const before = canvasDraws.length;

    sizeTo(canvas, 400, 188);
    held.resizeAll();

    expect([canvas.width, canvas.height]).toEqual([400, 188]);
    expect(canvasDraws.slice(before)).toEqual([[400, 188]]);
  } finally {
    drawing.destroy();
    held.restore();
  }
});

test("a still haze redraws its static frame once at a new size and draws nothing for an unchanged size", () => {
  const held = heldFrames();
  const container = document.createElement("div");
  const drawing = haze.mount(container, { motion: false });
  try {
    const canvas = container.querySelector("canvas")!;
    held.runFrames();
    const settled = canvasDraws.length;

    sizeTo(canvas, 400, 188);
    held.resizeAll();
    expect(canvasDraws.slice(settled)).toEqual([[400, 188]]);

    held.runFrames();
    held.resizeAll();
    held.runFrames();
    expect(canvasDraws.slice(settled)).toEqual([[400, 188]]);
  } finally {
    drawing.destroy();
    held.restore();
  }
});

test("a moving lava runs less than a second of simulation on mount, then finishes warming up over animation frames before revealing", () => {
  const threeSecondDraws = lavaAdvanceDraws(3);
  withLava(true, ({ handle, mountDraws, held }) => {
    expect(lastReveal).toBe(0);
    const hiddenDraws = warmUp(held);
    expect(lastReveal).toBeGreaterThan(0);

    const oneSecondDraws = countDraws(() => handle.advance(1));
    expect(mountDraws).toBeLessThan(oneSecondDraws);
    expect(hiddenDraws.length).toBeGreaterThan(1);
    expect(Math.max(...hiddenDraws)).toBeLessThan(oneSecondDraws);
    expect(mountDraws + sum(hiddenDraws)).toBeGreaterThanOrEqual(threeSecondDraws);
  });
});

test("a still lava finishes its full warm-up before drawing its still frame on mount, with Motion off or reduced motion", () => {
  const threeSecondDraws = lavaAdvanceDraws(3);
  const checkStill = (motion: boolean) => withLava(motion, ({ mountCanvasDrawAt }) => {
    expect(mountCanvasDrawAt).toHaveLength(1);
    expect(mountCanvasDrawAt[0]).toBeGreaterThanOrEqual(threeSecondDraws);
    expect(lastReveal).toBe(1);
  });
  checkStill(false);

  const media = spyOn(window, "matchMedia").mockImplementation((query: string) => ({ matches: query === "(prefers-reduced-motion: reduce)" }) as MediaQueryList);
  try {
    checkStill(true);
  } finally {
    media.mockRestore();
  }
});

test("a moving lava refill on resize resets reveal and spreads warm-up, while advance flushes any owed warm-up", () => {
  const threeSecondDraws = lavaAdvanceDraws(3);
  const oneSecondDraws = lavaAdvanceDraws(1);
  withLava(true, ({ handle, canvas, held }) => {
    warmUp(held);
    expect(lastReveal).toBeGreaterThan(0);

    sizeTo(canvas, 400, 188);
    const resizeDraws = countDraws(() => held.resizeAll());
    expect(resizeDraws).toBeLessThan(oneSecondDraws);
    expect(lastReveal).toBe(0);

    expect(resizeDraws + countDraws(() => handle.advance(1))).toBeGreaterThanOrEqual(threeSecondDraws + oneSecondDraws);
    expect(lastReveal).toBe(1);
  });
});

test("a moving lava resize redraws within one warm-up slice before paint and finishes warming up over later frames", () => {
  const threeSecondDraws = lavaAdvanceDraws(3);
  const halfSecondDraws = lavaAdvanceDraws(0.5);
  withLava(true, ({ canvas, held }) => {
    warmUp(held);
    expect(lastReveal).toBeGreaterThan(0);

    sizeTo(canvas, 400, 188);
    const rafDraws = countDraws(() => held.runFrames(40));
    const beforeObserver = canvasDraws.length;
    const observerDraws = countDraws(() => held.resizeAll());

    expect(rafDraws + observerDraws).toBeLessThan(halfSecondDraws);
    expect(canvasDraws.slice(beforeObserver)).toEqual([[400, 188]]);
    expect(lastReveal).toBe(0);

    const hiddenDraws = warmUp(held);
    expect(lastReveal).toBeGreaterThan(0);
    expect(hiddenDraws.length).toBeGreaterThan(1);
    expect(Math.max(...hiddenDraws)).toBeLessThan(halfSecondDraws);
    expect(rafDraws + observerDraws + sum(hiddenDraws)).toBeGreaterThanOrEqual(threeSecondDraws);
  });
});
