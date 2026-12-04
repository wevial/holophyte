import { afterAll, afterEach, beforeAll, beforeEach, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { readStoredScope } from "../../src/app/projects";
import { CONFIG_EDIT_OFF, PATH_MATCH_DEBOUNCE_MS } from "../../src/lib/config";
import type { DayLogPrefs, LedgerEntry, Status } from "../../src/lib/contract.gen";
import { EVERYTHING, type MergedRows } from "../../src/app/dayLog";
import { addressOf } from "../../src/lib/hosts";
import { tokenedFetch, type Fetch } from "../../src/lib/poll";
import { tokenKey } from "../../src/lib/token";
import { fakeDeps, NO_ATTENTION, peersFetch, settle, type StubDaemon } from "../harness";

const ORIGIN = "http://writer-host:7710";
const WRITER = "http://writer-host:7711";
const RUNNER = "http://runner-host:7710";
const working = await Bun.file(new URL("../../../tests/fixtures/serve/status.json", import.meta.url)).json() as Status;
const config = (path = "/srv/demo/config.toml") => Response.json({ text: "", values: {}, path, applies: "next loop start" });

const logged = (at: number, ticket: string, kind: string, text: string): LedgerEntry => ({ at, run: 1, ticket, pr_url: null, kind, source: "loop", text });
const LEDGERS: Record<string, LedgerEntry[]> = {
  [ORIGIN]: [
    logged(3, "DEMO-1", "merge", "MERGED to main as 5acc138."),
    logged(2, "DEMO-1", "round", "Round 2: APPROVE\nReviewer verdict:\nVERDICT: APPROVE"),
    logged(1, "DEMO-1", "round", "Round 1: REQUEST_CHANGES -> fix round\nReviewer findings:\n- p1 the limit"),
  ],
  [WRITER]: [logged(4, "WRITER-1", "merge", "MERGED to main as 3c9a2f1.")],
};

function fleet(
  configFetch: Fetch = async () => config(),
  dayLog: DayLogPrefs | null = null,
  configEdit = false,
  prefs: { mergedRows?: MergedRows; get?: () => Response | Promise<Response> | undefined; put?: () => Response | Promise<Response> | undefined } = {},
) {
  let storedDayLog = dayLog;
  let storedMergedRows = prefs.mergedRows;
  const puts: { body: unknown; authorization: string | null }[] = [];
  const status = (project: string, host: string): Status => ({ ...working, runs: [], project: `/srv/${project}`, host, config_edit: configEdit, admission: project === "relos" ? "held" : "enabled" });
  const demo = status("demo", "writer-host");
  const writer = status("writer", "writer-host");
  const daemons: Record<string, StubDaemon> = {
    [ORIGIN]: { status: demo, attention: { ...NO_ATTENTION, project: demo.project } },
    [WRITER]: { status: writer, attention: { ...NO_ATTENTION, project: writer.project } },
    [RUNNER]: { status: status("relos", "runner-host"), attention: { ...NO_ATTENTION, project: "/srv/relos" } },
  };
  const poll = peersFetch(ORIGIN, daemons);
  const fetch: Fetch = async (url, init) => {
    if (url === `${ORIGIN}/prefs`) {
      if (init?.method === "PUT") {
        const body = JSON.parse(String(init.body)) as { day_log?: DayLogPrefs | null; merged_rows?: MergedRows | null };
        puts.push({ body, authorization: new Headers(init.headers).get("authorization") });
        const answer = prefs.put?.();
        if (answer) return answer;
        if ("day_log" in body) storedDayLog = body.day_log ?? null;
        if ("merged_rows" in body) storedMergedRows = body.merged_rows ?? undefined;
        return Response.json({ day_log: storedDayLog, merged_rows: storedMergedRows, updated_ms: null });
      }
      const answer = prefs.get?.();
      if (answer) return answer;
      return Response.json({ day_log: storedDayLog, merged_rows: storedMergedRows, updated_ms: null });
    }
    const ledger = Object.keys(LEDGERS).find((base) => url.startsWith(`${base}/ledger?`));
    if (ledger) return Response.json({ entries: LEDGERS[ledger], active_outages: [], since: 0, limit: 1000 });
    return url.endsWith("/config") ? configFetch(url, init) : poll(url, init);
  };
  return {
    fetch,
    puts,
    setMergedRows: (next: MergedRows | undefined) => { storedMergedRows = next; },
    failRunner: () => { daemons[RUNNER] = { down: new Error("connection refused") }; },
    staleWriter: () => {
      for (const item of [demo, writer]) item.supervisor = { ...item.supervisor, state: "stale", heartbeat_age_ms: 600000 };
    },
  };
}

async function mount(hash: string, source = fleet()) {
  window.location.hash = hash;
  const fake = fakeDeps(tokenedFetch(source.fetch));
  const client = consoleQueryClient();
  render(<QueryClientProvider client={client}><ConsoleApp base={ORIGIN} pollDeps={fake.deps} /></QueryClientProvider>);
  await act(settle);
  await act(settle);
  return {
    ...source,
    evictPrefs: () => { client.removeQueries({ queryKey: ["prefs", ORIGIN] }); },
    poll: async () => {
      await act(async () => { await client.refetchQueries({ queryKey: ["fleet", ORIGIN] }); });
      await act(settle);
      await act(settle);
    },
  };
}

const switcher = () => screen.getByRole("button", { name: /Switch project$/ });
const projectOptions = () => within(screen.getByRole("listbox", { name: "Projects" })).getAllByRole("option");
async function pickProject(name: string) {
  fireEvent.click(switcher());
  await act(settle);
  fireEvent.click(projectOptions().find((option) => option.textContent?.startsWith(name))!);
  await act(settle);
}
const backLink = () => within(screen.getByRole("complementary", { name: "Console" })).getAllByRole("link", { name: "Settings" })[0]!;

const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;
beforeAll(() => happyDOM.setURL(`${ORIGIN}/`));
afterAll(() => happyDOM.setURL("about:blank"));

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  window.location.hash = "";
  localStorage.clear();
  sessionStorage.clear();
});

test("the footer counts failing hosts once across projects and keeps Settings outside the six page links, including folded", async () => {
  const view = await mount("#/");
  expect(screen.getByRole("link", { name: "Settings" }).querySelector("[data-badge]")).toBeNull();
  view.failRunner();
  await view.poll();
  const link = screen.getByRole("link", { name: "Settings, 1 host needs attention" });
  expect(link.getAttribute("href")).toMatch(/#\/settings\/general$/);
  expect(link.querySelector("[data-badge]")?.textContent).toBe("1");
  const pages = within(screen.getByRole("navigation", { name: "Pages" })).getAllByRole("link").filter((item) => !item.closest("ul"));
  expect(pages.map((item) => item.textContent?.replace(/\d+$/, ""))).toEqual(["Overview", "Runs", "Tickets", "Findings", "Scouts", "Flow"]);
  expect(screen.getAllByRole("link", { name: /^Settings/ })).toHaveLength(1);
  view.staleWriter();
  await view.poll();
  expect(screen.getByRole("link", { name: "Settings, 2 hosts need attention" }).querySelector("[data-badge]")?.textContent).toBe("2");
  fireEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }));
  expect(screen.getByRole("link", { name: "Settings, 2 hosts need attention" }).textContent).toBe("2");
});

test("Review presents ordered grouped sections with matching host badge and current links", async () => {
  const view = await mount("#/settings/review?project=demo");
  view.failRunner();
  await view.poll();
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Review");
  const nav = screen.getByRole("navigation", { name: "Settings sections" });
  const links = within(nav).getAllByRole("link");
  expect(links.map((link) => link.textContent)).toEqual(["Appearance", "Today's log", "Overview", "Hosts1", "General", "Review", "Agents", "Capture", "Hold", "Raw TOML"]);
  expect(nav.textContent).not.toContain("You · this browser");
  expect(links.filter((link) => link.getAttribute("aria-current") === "page").map((link) => link.textContent)).toEqual(["Review"]);
  const footer = screen.getByRole("link", { name: "Settings, 1 host needs attention" });
  expect(footer.getAttribute("aria-current")).toBe("page");
  expect(footer.getAttribute("href")).toMatch(/#\/settings\/general\?project=demo$/);
});

test("General's header holds its title and project alone, with no subtitle, file, revision or footer line", async () => {
  const saved = async () => Response.json({ text: "", values: {}, path: "/srv/demo/config.toml", applies: "next loop start", revision: "3f9a2c1" + "a".repeat(57), saved: { at_ms: 1791969120000, actor: "maintainer" }, modified_ms: 1791969120000 });
  await mount("#/settings/general?project=demo", fleet(saved));
  const title = screen.getByRole("heading", { level: 1, name: "General · demo" });
  expect(title.closest("header")!.textContent).toBe("General · demo");
  const page = screen.getByRole("region", { name: "General · demo" });
  expect(within(page).getByRole("group", { name: "Merge mode" })).toBeTruthy();
  expect(page.querySelector("footer")).toBeNull();
  for (const gone of ["config.toml", "3f9a2c1", "[merge]", "saved "]) expect(page.textContent).not.toContain(gone);
});

const AGENTS = { agents: { implementer: { command: "claude --model opus -p", profile: "opus", fallback: "codex exec" }, adjudicator: "claude -p" } };
const agentsConfig = async () => Response.json({ text: "", values: AGENTS, path: "/srv/demo/config.toml", applies: "next loop start", revision: "a".repeat(64) });
const valueSide = (name: string) => screen.getByRole("group", { name }).children[1] as HTMLElement;

test("Agents rows share one fixed-width value column with each route line directly under its field", async () => {
  await mount("#/settings/agents?project=demo", fleet(agentsConfig));
  const routes = { Implementer: "runs claude opus", Reviewer: "runs codex gpt-6-astra", Adjudicator: "runs codex gpt-6-astra" };
  const columns = Object.keys(routes).map((name) => screen.getByRole("group", { name }).className.split(" ").filter((name) => name.startsWith("min-[860px]:grid-cols-")));
  expect(columns[0]).toEqual(["min-[860px]:grid-cols-[minmax(0,1fr)_300px]"]);
  expect(columns.slice(1)).toEqual([columns[0]!, columns[0]!]);
  for (const [name, route] of Object.entries(routes)) {
    const [field, status, ...rest] = Array.from(valueSide(name).children);
    expect(rest).toHaveLength(0);
    expect(field!.matches("input, pre") || field!.querySelector("pre") !== null).toBe(true);
    expect(within(status as HTMLElement).getByText(route)).toBeTruthy();
    expect(screen.getByRole("group", { name }).querySelector("p.w-full")).toBeNull();
  }
});

const COUNTS: Record<string, number> = { "console/src/*": 214, "nope/*": 0, "console/build.ts": 1 };

function pathMatchesFleet() {
  const asked: { key: string | null; entries: string[] }[] = [];
  const source = fleet(async () => Response.json({ text: "", values: { merge: { ui_paths: ["console/src/*", "nope/*"] } }, path: "/srv/demo/config.toml", applies: "next loop start", revision: "a".repeat(64) }));
  const fetch: Fetch = async (url, init) => {
    if (!url.startsWith(`${ORIGIN}/config/path-matches?`)) return source.fetch(url, init);
    const query = new URL(url).searchParams;
    const entries = query.getAll("entry");
    asked.push({ key: query.get("key"), entries });
    return Response.json({ ref: "main", sha: "0123456789ab", matches: entries.map((entry) => ({ entry, count: COUNTS[entry] ?? 0 })) });
  };
  return { source: { ...source, fetch }, asked };
}

const matchLines = () => within(screen.getByRole("list", { name: "UI paths matches" })).getAllByRole("listitem");

test("each UI paths line is followed by its count on main, a line matching nothing in the danger ink, and an edit asks again after the debounce", async () => {
  const { source, asked } = pathMatchesFleet();
  await mount("#/settings/capture?project=demo", source);
  await act(settle);
  const area = screen.getByRole("textbox", { name: "UI paths" });
  expect(area.nextElementSibling).toBe(screen.getByRole("list", { name: "UI paths matches" }));
  expect(matchLines().map((line) => line.textContent)).toEqual(["console/src/* · 214 files", "nope/* · matches nothing"]);
  expect(matchLines().map((line) => line.classList.contains("text-bad"))).toEqual([false, true]);
  expect(asked).toEqual([{ key: "merge.ui_paths", entries: ["console/src/*", "nope/*"] }]);
  fireEvent.change(area, { target: { value: "console/src/*\nconsole/build.ts" } });
  await act(settle);
  expect(asked).toHaveLength(1);
  await act(() => new Promise((resolve) => setTimeout(resolve, PATH_MATCH_DEBOUNCE_MS + 50)));
  await act(settle);
  expect(asked.at(-1)).toEqual({ key: "merge.ui_paths", entries: ["console/src/*", "console/build.ts"] });
  expect(matchLines().map((line) => line.textContent)).toEqual(["console/src/* · 214 files", "console/build.ts · 1 file"]);
});

const TREE = {
  ref: "main", sha: "0123456789ab", files: 4,
  dirs: [
    { path: "", files: 4, dirs: ["console", "docs"], leaves: [] },
    { path: "console", files: 3, dirs: ["src"], leaves: ["build.ts"] },
    { path: "console/src", files: 2, dirs: [], leaves: ["a.ts", "b.ts"] },
    { path: "docs", files: 1, dirs: [], leaves: ["x.md"] },
  ],
};

function treeFleet(uiPaths: string[], tree: () => Response = () => Response.json(TREE)) {
  const source = fleet(async () => Response.json({ text: "", values: { merge: { ui_paths: uiPaths } }, path: "/srv/demo/config.toml", applies: "next loop start", revision: "a".repeat(64) }));
  const fetch: Fetch = async (url, init) => {
    if (url === `${ORIGIN}/config/tracked-tree`) return tree();
    if (!url.startsWith(`${ORIGIN}/config/path-matches?`)) return source.fetch(url, init);
    const entries = new URL(url).searchParams.getAll("entry");
    return Response.json({ ref: "main", sha: "0123456789ab", matches: entries.map((entry) => ({ entry, count: COUNTS[entry] ?? 0 })) });
  };
  return { ...source, fetch };
}

async function mountTree(source: ReturnType<typeof treeFleet>) {
  await mount("#/settings/capture?project=demo", source);
  await act(settle);
}

const pick = (name: string) => fireEvent.click(within(screen.getByRole("group", { name: "UI paths view" })).getByRole("button", { name }));
const treeItem = (name: string) => screen.getByRole("treeitem", { name });
const treeBox = (name: string) => treeItem(name).querySelector<HTMLElement>('[data-slot="tree-checkbox"]')!;
const patterns = () => within(screen.getByRole("list", { name: "UI paths patterns" })).getAllByRole("listitem").map((item) => item.textContent);

test("in Tree view the tree uses one tab stop and arrows, Home, End and typeahead walk, open and close it", async () => {
  await mountTree(treeFleet([]));
  pick("Tree");
  const tree = screen.getByRole("tree", { name: "UI paths tree" });
  const top = within(tree).getAllByRole("treeitem");
  expect(top.map((item) => item.getAttribute("aria-label"))).toEqual(["console/", "docs/"]);
  expect(top.map((item) => item.getAttribute("aria-expanded"))).toEqual(["false", "false"]);
  expect(top.filter((item) => item.getAttribute("tabindex") === "0")).toHaveLength(1);
  await act(async () => { treeItem("console/").focus(); });
  fireEvent.keyDown(treeItem("console/"), { key: "ArrowRight" });
  expect(treeItem("console/").getAttribute("aria-expanded")).toBe("true");
  fireEvent.keyDown(treeItem("console/"), { key: "ArrowRight" });
  expect(document.activeElement).toBe(treeItem("console/src/"));
  fireEvent.keyDown(treeItem("console/src/"), { key: "ArrowLeft" });
  expect(document.activeElement).toBe(treeItem("console/"));
  fireEvent.keyDown(treeItem("console/"), { key: "ArrowLeft" });
  expect(treeItem("console/").getAttribute("aria-expanded")).toBe("false");
  fireEvent.keyDown(treeItem("console/"), { key: "End" });
  expect(document.activeElement).toBe(treeItem("docs/"));
  fireEvent.keyDown(treeItem("docs/"), { key: "Home" });
  expect(document.activeElement).toBe(treeItem("console/"));
  fireEvent.keyDown(treeItem("console/"), { key: "d" });
  expect(document.activeElement).toBe(treeItem("docs/"));
});

test("in Tree view pressing Space on console/src/ then console/build.ts writes those two lines with console/ mixed and 3 of 4 covered, and checking console/ folds them to console/*", async () => {
  await mountTree(treeFleet([]));
  pick("Tree");
  expect(screen.queryByRole("textbox", { name: "UI paths" })).toBeNull();
  await act(async () => { treeItem("console/").focus(); });
  fireEvent.keyDown(treeItem("console/"), { key: "ArrowRight" });
  await act(async () => { treeItem("console/src/").focus(); });
  fireEvent.keyDown(treeItem("console/src/"), { key: " " });
  await act(async () => { treeItem("console/build.ts").focus(); });
  fireEvent.keyDown(treeItem("console/build.ts"), { key: " " });
  expect(patterns()).toEqual(["console/src/* · 2 files", "console/build.ts · 1 file"]);
  expect(treeItem("console/").getAttribute("aria-checked")).toBe("mixed");
  expect(treeItem("console/").hasAttribute("data-indeterminate")).toBe(true);
  expect(treeBox("console/").hasAttribute("data-indeterminate")).toBe(true);
  expect(treeBox("console/").hasAttribute("data-unchecked")).toBe(false);
  expect(treeItem("docs/").getAttribute("aria-checked")).toBe("false");
  expect(screen.getByLabelText("UI paths covered").textContent).toBe("3 of 4 tracked files");
  pick("Text");
  expect((screen.getByRole("textbox", { name: "UI paths" }) as HTMLTextAreaElement).value).toBe("console/src/*\nconsole/build.ts");
  pick("Tree");
  await act(async () => { treeItem("console/").focus(); });
  fireEvent.keyDown(treeItem("console/"), { key: " " });
  expect(patterns()).toEqual(["console/* · 3 files"]);
  expect(treeItem("console/").getAttribute("aria-checked")).toBe("true");
  expect(treeBox("console/").hasAttribute("data-checked")).toBe(true);
  expect(treeBox("console/").hasAttribute("data-indeterminate")).toBe(false);
});

test("checking a folder's sole tracked file writes that file rather than broadening to the folder pattern", async () => {
  await mountTree(treeFleet([]));
  pick("Tree");
  fireEvent.click(treeItem("docs/"));
  fireEvent.click(treeBox("docs/x.md"));
  expect(patterns()).toEqual(["docs/x.md · 1 file"]);
  expect(treeItem("docs/").getAttribute("aria-checked")).toBe("mixed");
  expect(treeItem("docs/x.md").getAttribute("aria-checked")).toBe("true");
});

test("a pattern the tree cannot show is kept from text while checking docs/ adds docs/*", async () => {
  await mountTree(treeFleet(["console/src/*", "*.css"]));
  pick("Tree");
  expect(patterns()).toEqual(["console/src/* · 2 files", "*.css · kept from text"]);
  fireEvent.click(treeBox("docs/"));
  expect(patterns()).toEqual(["console/src/* · 2 files", "*.css · kept from text", "docs/* · 1 file"]);
  pick("Text");
  expect((screen.getByRole("textbox", { name: "UI paths" }) as HTMLTextAreaElement).value).toBe("console/src/*\n*.css\ndocs/*");
});

test("a kept pattern covers what Python's fnmatchcase covers, a reversed range dropped rather than refused", async () => {
  await mountTree(treeFleet(["docs/[z-ax].md", "[z-a].ts"]));
  pick("Tree");
  expect(patterns()).toEqual(["docs/[z-ax].md · kept from text", "[z-a].ts · kept from text"]);
  expect(screen.getByLabelText("UI paths covered").textContent).toBe("1 of 4 tracked files");
});

test("a kept ? matches one character outside the Basic Multilingual Plane, as fnmatchcase does", async () => {
  const tree = {
    ref: "main", sha: "0123456789ab", files: 2,
    dirs: [
      { path: "", files: 2, dirs: ["styles"], leaves: [] },
      { path: "styles", files: 2, dirs: [], leaves: ["😀.css", "ab.css"] },
    ],
  };
  await mountTree(treeFleet(["styles/?.css"], () => Response.json(tree)));
  pick("Tree");
  expect(screen.getByLabelText("UI paths covered").textContent).toBe("1 of 2 tracked files");
});

test("a kept pattern of many stars against a long tracked name renders the tree without backtracking for seconds", async () => {
  const name = `${"a".repeat(60)}.tsx`;
  const tree = { ref: "main", sha: "0123456789ab", files: 1, dirs: [{ path: "", files: 1, dirs: ["src"], leaves: [] }, { path: "src", files: 1, dirs: [], leaves: [name] }] };
  await mountTree(treeFleet([`${"*a".repeat(8)}b`], () => Response.json(tree)));
  const started = performance.now();
  pick("Tree");
  expect(performance.now() - started).toBeLessThan(1000);
  expect(screen.getByLabelText("UI paths covered").textContent).toBe("0 of 1 tracked file");
});

test("unchecking a folder a checked folder above it repeats unchecks it, and unchecking the outer one leaves nothing under it", async () => {
  await mountTree(treeFleet(["console/*", "console/src/*"]));
  pick("Tree");
  fireEvent.click(treeItem("console/"));
  fireEvent.click(treeBox("console/src/"));
  expect(treeItem("console/src/").getAttribute("aria-checked")).toBe("false");
  expect(patterns()).toEqual(["console/build.ts · 1 file"]);
  cleanup();
  await mountTree(treeFleet(["console/*", "console/src/*"]));
  fireEvent.click(treeBox("console/"));
  expect(screen.queryByRole("list", { name: "UI paths patterns" })).toBeNull();
  expect(screen.getByLabelText("UI paths covered").textContent).toBe("0 of 4 tracked files");
});

test("a tracked path holding glob characters is written escaped, so the written pattern matches it", async () => {
  const tree = {
    ref: "main", sha: "0123456789ab", files: 2,
    dirs: [
      { path: "", files: 2, dirs: ["app"], leaves: [] },
      { path: "app", files: 2, dirs: ["[slug]"], leaves: ["a?.ts"] },
      { path: "app/[slug]", files: 1, dirs: [], leaves: ["page.tsx"] },
    ],
  };
  await mountTree(treeFleet([], () => Response.json(tree)));
  pick("Tree");
  fireEvent.click(treeItem("app/"));
  fireEvent.click(treeBox("app/[slug]/"));
  fireEvent.click(treeBox("app/a?.ts"));
  expect(patterns()).toEqual(["app/[[]slug]/* · 1 file", "app/a[?].ts · 1 file"]);
  expect(treeItem("app/").getAttribute("aria-checked")).toBe("mixed");
  pick("Text");
  expect((screen.getByRole("textbox", { name: "UI paths" }) as HTMLTextAreaElement).value).toBe("app/[[]slug]/*\napp/a[?].ts");
  pick("Tree");
  fireEvent.click(treeItem("app/"));
  expect(treeItem("app/[slug]/").getAttribute("aria-checked")).toBe("true");
});

test("unchecking one file under a checked folder writes its remaining siblings in place of the folder", async () => {
  await mountTree(treeFleet(["console/*"]));
  pick("Tree");
  fireEvent.click(treeItem("console/"));
  fireEvent.click(treeItem("console/src/"));
  fireEvent.click(treeBox("console/src/a.ts"));
  expect(patterns()).toEqual(["console/src/b.ts · 1 file", "console/build.ts · 1 file"]);
  expect(treeItem("console/").getAttribute("aria-checked")).toBe("mixed");
  expect(screen.getByLabelText("UI paths covered").textContent).toBe("2 of 4 tracked files");
});

test("switching Tree to Text shows the same lines with their counts on main, the view is remembered, and a 413 tree offers Text only", async () => {
  await mountTree(treeFleet(["console/src/*", "console/build.ts"]));
  pick("Tree");
  expect(screen.queryByRole("list", { name: "UI paths matches" })).toBeNull();
  pick("Text");
  await act(settle);
  expect((screen.getByRole("textbox", { name: "UI paths" }) as HTMLTextAreaElement).value).toBe("console/src/*\nconsole/build.ts");
  expect(matchLines().map((line) => line.textContent)).toEqual(["console/src/* · 214 files", "console/build.ts · 1 file"]);
  pick("Tree");
  cleanup();
  await mountTree(treeFleet(["console/src/*"]));
  expect(screen.getByRole("button", { name: "Tree" }).getAttribute("aria-pressed")).toBe("true");
  expect(screen.getByRole("tree", { name: "UI paths tree" })).toBeTruthy();
  cleanup();
  await mountTree(treeFleet(["console/src/*"], () => Response.json({ error: "main tracks 20001 files", files: 20001, limit: 20000 }, { status: 413 })));
  expect(screen.queryByRole("group", { name: "UI paths view" })).toBeNull();
  expect(screen.queryByRole("tree", { name: "UI paths tree" })).toBeNull();
  expect((screen.getByRole("textbox", { name: "UI paths" }) as HTMLTextAreaElement).value).toBe("console/src/*");
});

test("an implementer inline table shows read-only in full in a pre with a link to Raw TOML, and an absent reviewer shows no default tag", async () => {
  await mount("#/settings/agents?project=demo", fleet(agentsConfig));
  const implementer = within(screen.getByRole("group", { name: "Implementer" }));
  expect(JSON.parse(implementer.getByLabelText("Implementer").textContent!)).toEqual(AGENTS.agents.implementer);
  expect(implementer.getByLabelText("Implementer").tagName).toBe("PRE");
  expect(screen.getByRole("group", { name: "Implementer" }).querySelector("input, textarea")).toBeNull();
  expect((implementer.getByRole("link", { name: "Edit in Raw TOML" }) as HTMLAnchorElement).hash).toBe("#/settings/toml?project=demo");
  const reviewer = within(screen.getByRole("group", { name: "Reviewer" }));
  expect((reviewer.getByRole("textbox", { name: "Reviewer" }) as HTMLInputElement).placeholder).toBe("the default route");
  expect(reviewer.queryByText("default")).toBeNull();
});

test("the sidebar's project switcher remembers the choice and names held projects; an unscoped Settings uses the first without rewriting", async () => {
  const view = await mount("#/settings/general?project=demo");
  view.failRunner();
  await view.poll();
  await pickProject("writer");
  expect(readStoredScope()).toBe("writer");
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("General · writer");
  expect(switcher().getAttribute("aria-label")).toBe("Project: writer. Switch project");
  fireEvent.click(switcher());
  await act(settle);
  expect(projectOptions().find((option) => option.textContent?.startsWith("relos"))?.textContent).toContain("held");
  fireEvent.click(projectOptions().find((option) => option.textContent?.startsWith("relos"))!);
  await act(settle);
  const nav = screen.getByRole("navigation", { name: "Settings sections" });
  expect(within(nav).getByRole("link", { name: /^Hold/ }).textContent).toContain("held");
  cleanup();
  await mount("#/settings");
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("General · demo");
  expect(switcher().getAttribute("aria-label")).toBe("Project: demo. Switch project");
  expect(window.location.hash).toBe("#/settings");
});

test("project panels distinguish pending, disabled and failed config reads while Hold retains its heading", async () => {
  const cases: [Fetch, string][] = [
    [() => new Promise(() => {}), "Reading config.toml for demo from writer-host…"],
    [async () => new Response("not found", { status: 404 }), CONFIG_EDIT_OFF],
    [async () => { throw new Error("connection refused"); }, "writer-host did not answer /config: connection refused"],
  ];
  for (const [fetch, message] of cases) {
    await mount("#/settings/general?project=demo", fleet(fetch));
    expect(screen.getByText(message)).toBeTruthy();
    fireEvent.click(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("link", { name: "Hold" }));
    await act(settle);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Hold");
    cleanup();
  }
});

test("an unknown project's panels report no matching host and selecting a known project starts a config read", async () => {
  await mount("#/settings/general?project=unknown", fleet(() => new Promise(() => {})));
  for (const label of ["General", "Review", "Agents", "Capture", "Hold", "Raw TOML"]) {
    fireEvent.click(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("link", { name: label }));
    await act(settle);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(label === "General" ? "General · unknown" : label);
    expect(screen.getByText("No host is available for unknown.")).toBeTruthy();
    expect(screen.queryByText(/^Reading config.toml/)).toBeNull();
  }
  await pickProject("demo");
  expect(screen.getByText("Reading config.toml for demo from writer-host…")).toBeTruthy();
  expect(screen.queryByText("No host is available for unknown.")).toBeNull();
});

test("factory and browser tabs have their own panels", async () => {
  await mount("#/settings/general?project=demo", fleet(async () => config("/srv/demo/custom.toml")));
  for (const label of ["Hosts", "Appearance"]) {
    fireEvent.click(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("link", { name: label }));
    await act(settle);
    expect(screen.getByRole("heading", { level: 1, name: label })).toBeTruthy();
    if (label === "Hosts") expect(screen.getAllByRole("article")).toHaveLength(3);
    else expect(screen.getByRole("radiogroup", { name: "Theme" })).toBeTruthy();
  }
});

test("Raw TOML drops the page's width cap and sizes its editor to the viewport with a 360px floor, while General keeps the cap", async () => {
  const toml = async () => Response.json({ text: "[loop]\nworkers = 2\n", values: {}, path: "/srv/demo/config.toml", applies: "next loop start", revision: "3f9a2c1b" + "a".repeat(56), saved: null, modified_ms: null });
  await mount("#/settings/toml?project=demo", fleet(toml));
  const classes = (element: Element) => element.className.split(/\s+/);
  expect(classes(screen.getByRole("region", { name: "Raw TOML" }).firstElementChild!)).not.toContain("max-w-[1180px]");
  const scroller = classes(screen.getByRole("textbox", { name: "config.toml for demo" }).closest("[data-toml-scroller]")!);
  expect(scroller).not.toContain("h-[360px]");
  expect(scroller.filter((name) => /^h-\[max\(360px,calc\(100dvh-\d+px\)\)\]$/.test(name))).toHaveLength(1);
  fireEvent.click(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("link", { name: "General" }));
  await act(settle);
  expect(classes(screen.getByRole("region", { name: "General · demo" }).firstElementChild!)).toContain("max-w-[1180px]");
});

test("on Appearance the sidebar holds the Settings sections in place of the Pages nav, and the page holds only that section", async () => {
  await mount("#/settings/appearance");
  const sidebar = screen.getByRole("complementary", { name: "Console" });
  expect(within(sidebar).queryByRole("navigation", { name: "Pages" })).toBeNull();
  const footer = within(sidebar).getByRole("contentinfo");
  expect(within(footer).getByRole("link", { name: "Settings" })).toBeTruthy();
  expect(within(within(footer).getByRole("group", { name: "Theme" })).getAllByRole("button").map((button) => button.getAttribute("aria-label"))).toEqual(["Dawn", "Night", "System"]);
  expect(screen.getAllByRole("navigation", { name: "Settings sections" })).toHaveLength(1);
  expect(screen.getAllByRole("button", { name: /Switch project$/ }).every((button) => sidebar.contains(button))).toBe(true);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Appearance");
});

test("Back links to the page Settings was opened from, with its search, after moving between sections and projects", async () => {
  await mount("#/runs?project=demo&state=failed");
  await act(async () => fireEvent.click(screen.getByRole("link", { name: "Settings" })));
  await act(settle);
  await act(async () => fireEvent.click(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("link", { name: "Review" })));
  await act(settle);
  await pickProject("writer");
  expect(window.location.hash).toBe("#/settings/review?project=writer");
  const back = backLink();
  expect(back.getAttribute("href")).toMatch(/#\/runs\?project=demo&state=failed$/);
  await act(async () => fireEvent.click(back));
  await act(settle);
  expect(window.location.hash).toBe("#/runs?project=demo&state=failed");
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Runs");
});

test("Settings as the first page loaded goes Back to the Overview in its scope", async () => {
  await mount("#/settings/general?project=demo");
  const back = backLink();
  expect(back.getAttribute("href")).toMatch(/#\/\?project=demo$/);
  await act(async () => fireEvent.click(back));
  await act(settle);
  expect(window.location.hash).toBe("#/?project=demo");
  expect(within(screen.getByRole("navigation", { name: "Pages" })).getByRole("link", { name: /^Overview/ }).getAttribute("aria-current")).toBe("page");
});

test("a folded sidebar draws unfolded without its fold button on Settings, and folds again on Back without rewriting the stored fold", async () => {
  localStorage.setItem("holophyte.next.rail", "folded");
  await mount("#/");
  const sidebar = () => screen.getByRole("complementary", { name: "Console" });
  expect(sidebar().getAttribute("data-folded")).toBe("true");
  await act(async () => fireEvent.click(screen.getByRole("link", { name: "Settings" })));
  await act(settle);
  expect(sidebar().getAttribute("data-folded")).toBe("false");
  expect(screen.queryByRole("button", { name: /^(Expand|Collapse) sidebar$/ })).toBeNull();
  await act(async () => fireEvent.click(backLink()));
  await act(settle);
  expect(window.location.hash).toBe("#/");
  expect(sidebar().getAttribute("data-folded")).toBe("true");
  expect(screen.getByRole("button", { name: "Expand sidebar" })).toBeTruthy();
  expect(localStorage.getItem("holophyte.next.rail")).toBe("folded");
});

test("an unknown Settings tab shows the console not-found page", async () => {
  await mount("#/settings/nope");
  expect(screen.getByText("There is no page here.")).toBeTruthy();
  expect(screen.queryByRole("navigation", { name: "Settings sections" })).toBeNull();
});

const GROUPS = ["Outcomes", "Needs you", "Operator actions", "Review rounds", "Babysit and CI", "Supervisor and system"];
const box = (name: string) => screen.getByRole("checkbox", { name }) as HTMLInputElement;
const pressed = () => within(screen.getByRole("group", { name: "Preset" })).getAllByRole("button").filter((button) => button.getAttribute("aria-pressed") === "true").map((button) => button.textContent);
const ticked = () => screen.getAllByRole("checkbox").filter((input) => (input as HTMLInputElement).checked).map((input) => input.getAttribute("aria-label"));
const HIGHLIGHT_TICKS = ["Merged", "Failed", "Needs you", "Parked", "Merge requeued", "Operator actions", "Requeues", "Steers", "Notes", "Approvals", "Pause, abort, start", "Factory amendments", "demo", "writer", "relos"];
const logPhrases = () => Array.from(screen.getByRole("complementary", { name: "Today" }).querySelectorAll("li"), (row) => {
  const key = row.querySelector('a[href*="/tickets/"]')?.textContent;
  return key ? `${key} ${row.querySelector("[data-phrase]")?.textContent}` : null;
}).filter(Boolean);
const preview = () => screen.getByRole("complementary", { name: "Today's log preview" });
const previewPhrases = () => Array.from(preview().querySelectorAll("li"), (row) => row.querySelector("[data-phrase]")?.textContent).filter(Boolean);
const toOverview = async () => {
  await act(async () => backLink().click());
  await act(settle);
  await act(settle);
};
const click = async (element: HTMLElement) => {
  await act(async () => fireEvent.click(element));
  await act(settle);
};

test("Today's log is the second You tab, with the Preset control, one section per group in one container and a Projects section", async () => {
  await mount("#/settings/log");
  await act(settle);
  const nav = screen.getByRole("navigation", { name: "Settings sections" });
  expect(within(nav).getByRole("link", { name: "Today's log" }).getAttribute("href")).toMatch(/#\/settings\/log$/);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Today's log");
  expect(within(screen.getByRole("group", { name: "Preset" })).getAllByRole("button").map((button) => button.textContent)).toEqual(["Highlights", "Everything", "Manual"]);
  expect(pressed()).toEqual(["Highlights"]);
  expect(screen.queryAllByText(/^Preset$/)).toEqual([]);
  const header = screen.getByRole("group", { name: "Preset" }).closest("header")!;
  expect(header.contains(screen.getByRole("heading", { level: 1, name: "Today's log" }))).toBe(true);
  expect(header.className).toEqual(expect.stringContaining("border-b border-rule"));
  expect(header.parentElement!.className).not.toContain("bg-paper");
  const sections = screen.getAllByRole("region").filter((region) => [...GROUPS, "Projects"].includes(region.getAttribute("aria-label") ?? ""));
  expect(sections.map((section) => section.getAttribute("aria-label"))).toEqual([...GROUPS, "Projects"]);
  expect(new Set(sections.map((section) => section.parentElement)).size).toBe(1);
  expect(within(sections[0]!).getAllByRole("checkbox").map((input) => input.getAttribute("aria-label"))).toEqual(["Outcomes", "Merged", "Failed", "PR opened"]);
  expect(within(sections.at(-1)!).getAllByRole("checkbox").map((input) => input.getAttribute("aria-label"))).toEqual(["demo", "writer", "relos"]);
  expect(box("PR opened").checked).toBe(false);
  expect([box("Outcomes").indeterminate, box("Outcomes").checked]).toEqual([true, false]);
  expect(ticked()).toEqual(HIGHLIGHT_TICKS);
});

test("ticking Verdicts selects Manual and adds the verdicts to the preview and the log; a cleared project leaves it; the presets set the boxes", async () => {
  await mount("#/settings/log");
  await act(settle);
  expect(previewPhrases()).toEqual(["merged", "merged"]);
  expect(within(preview()).getByText("2 of 4")).toBeTruthy();
  await click(box("Verdicts"));
  expect(previewPhrases()).toEqual(["merged", "merged", "review round 2: approve", "review round 1: changes asked"]);
  expect(within(preview()).getByText("4 of 4")).toBeTruthy();
  expect(pressed()).toEqual(["Manual"]);
  expect(box("Review rounds").indeterminate).toBe(true);
  await toOverview();
  expect(logPhrases()).toEqual(["WRITER-1 merged", "DEMO-1 merged", "DEMO-1 review round 2: approve", "DEMO-1 review round 1: changes asked"]);

  await click(screen.getByRole("link", { name: "Filter Today's log" }));
  await click(box("writer"));
  await toOverview();
  expect(logPhrases()).toEqual(["DEMO-1 merged", "DEMO-1 review round 2: approve", "DEMO-1 review round 1: changes asked"]);

  await click(screen.getByRole("link", { name: "Filter Today's log" }));
  const before = ticked();
  await click(screen.getByRole("button", { name: "Manual" }));
  expect(ticked()).toEqual(before);
  await click(screen.getByRole("button", { name: "Everything" }));
  expect(screen.getAllByRole("checkbox").every((input) => (input as HTMLInputElement).checked)).toBe(true);
  await toOverview();
  expect(logPhrases()).toEqual(["WRITER-1 merged", "DEMO-1 merged", "DEMO-1 review round 2: approve", "DEMO-1 review round 1: changes asked"]);
  expect(screen.queryByRole("button", { name: /^(Show all|Highlights only)/ })).toBeNull();
  await click(screen.getByRole("link", { name: "Filter Today's log" }));
  await click(screen.getByRole("button", { name: "Highlights" }));
  expect(ticked()).toEqual(HIGHLIGHT_TICKS);
});

test("a tick on a saved preset keeps the projects it hides, on the page and in the PUT", async () => {
  for (const preset of ["highlights", "everything"] as const) {
    const view = await mount("#/settings/log", fleet(undefined, { preset, items: {}, projects: { writer: false } }));
    await act(settle);
    await click(box("Verdicts"));
    expect(box("writer").checked).toBe(false);
    expect((view.puts.at(-1)!.body as { day_log: DayLogPrefs }).day_log.projects).toEqual({ writer: false });
    expect(within(preview()).queryByRole("link", { name: "WRITER-1" })).toBeNull();
    cleanup();
  }
});

test("a tick sends one PUT /prefs with the page's bearer, and a page reading that filter back shows Manual and the verdicts", async () => {
  localStorage.setItem(tokenKey(addressOf(ORIGIN)), "machine-token");
  const view = await mount("#/settings/log");
  await act(settle);
  await click(box("Verdicts"));
  expect(view.puts).toHaveLength(1);
  expect(view.puts[0]!.authorization).toBe("Bearer machine-token");
  const saved = (view.puts[0]!.body as { day_log: DayLogPrefs }).day_log;
  expect([saved.preset, saved.items.verdicts]).toEqual(["manual", true]);
  cleanup();

  await mount("#/settings/log", fleet(undefined, { preset: "manual", items: { verdicts: true }, projects: {} }));
  await act(settle);
  expect(pressed()).toEqual(["Manual"]);
  expect([box("Verdicts").checked, box("Merged").checked, box("PR opened").checked]).toEqual([true, true, false]);
  cleanup();

  await mount("#/settings/log", fleet(undefined, { preset: "everything", items: { merged: true }, projects: {} }));
  await act(settle);
  expect(pressed()).toEqual(["Everything"]);
  expect([box("Merged").checked, box("Verdicts").checked, box("PR opened").checked, box("Parked").checked]).toEqual([true, false, false, true]);
  expect(previewPhrases()).toEqual(["merged", "merged"]);
});

const adversaryRow = () => within(screen.getByRole("group", { name: "Adversary" }));
const adversaryPressed = () => adversaryRow().getAllByRole("button").map((button) => [button.textContent, button.getAttribute("aria-pressed")]);
const adversaryLine = () => adversaryRow().getAllByRole("button")[0]!.parentElement!.nextElementSibling?.textContent;
const adversaryConfig = (adversary: boolean) => Response.json({ text: `[review]\nadversary = ${adversary}\n`, values: { review: { adversary } }, path: "/srv/demo/config.toml", applies: "next loop start", revision: "a".repeat(64) });
const AUTO_LINE = "A light pass on medium-risk rounds and a full pass on high-risk rounds.";

test("Review shows Adversary as Off, High and Auto with Off picked and its line under the control when unset or false", async () => {
  await mount("#/settings/review?project=demo");
  expect(adversaryRow().getByText("A second reviewer that tries to break risky changes.")).toBeTruthy();
  expect(adversaryRow().queryByRole("switch")).toBeNull();
  expect(adversaryPressed()).toEqual([["Off", "true"], ["High", "false"], ["Auto", "false"]]);
  expect(new Set(adversaryRow().getAllByRole("button").map((button) => button.parentElement)).size).toBe(1);
  expect(adversaryLine()).toBe("No adversary pass.");
  cleanup();

  await mount("#/settings/review?project=demo", fleet(async () => adversaryConfig(false)));
  expect(adversaryPressed()).toEqual([["Off", "true"], ["High", "false"], ["Auto", "false"]]);
  expect(adversaryLine()).toBe("No adversary pass.");
  expect(adversaryRow().queryByText("default")).toBeNull();
});

test("Review maps adversary = true to Auto, updates the line when High is picked and stages adversary = \"high\"", async () => {
  const writes: unknown[] = [];
  const trueConfig: Fetch = async (_url, init) => {
    if (init?.method !== "PUT") return adversaryConfig(true);
    writes.push(JSON.parse(String(init.body)));
    return Response.json({ revision: "b".repeat(64), applies: "next loop start" });
  };
  await mount("#/settings/review?project=demo", fleet(trueConfig, null, true));
  expect(adversaryPressed()).toEqual([["Off", "false"], ["High", "false"], ["Auto", "true"]]);
  expect(adversaryLine()).toBe(AUTO_LINE);

  fireEvent.click(adversaryRow().getByRole("button", { name: "High" }));
  expect(adversaryPressed()).toEqual([["Off", "false"], ["High", "true"], ["Auto", "false"]]);
  expect(adversaryLine()).toBe("A full pass on high-risk rounds only.");
  expect(adversaryRow().getByText("Auto → High · applies at the next loop start")).toBeTruthy();

  fireEvent.click(adversaryRow().getByRole("button", { name: "Auto" }));
  expect(screen.queryByRole("region", { name: "Unsaved changes" })).toBeNull();
  expect(adversaryLine()).toBe(AUTO_LINE);

  fireEvent.click(adversaryRow().getByRole("button", { name: "High" }));
  fireEvent.click(within(screen.getByRole("region", { name: "Unsaved changes" })).getByRole("button", { name: "Save" }));
  const dialog = screen.getByRole("alertdialog", { name: "Save these changes?" });
  expect(dialog.textContent).toContain("− adversary = true");
  expect(dialog.textContent).toContain('+ adversary = "high"');
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  await act(settle);
  await act(settle);
  expect(writes).toEqual([{ patch: { "review.adversary": "high" } }]);
});

const mergedRows = () => within(screen.getByRole("group", { name: "Merged rows" }));
const mergedRowsPressed = () => mergedRows().getAllByRole("button").map((button) => [button.textContent, button.getAttribute("aria-pressed")]);
const openTab = (name: string) => click(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("link", { name }));

test("Overview is in the You group after Today's log, defaults Merged rows to 10 when unset or unreadable, and presses the saved count", async () => {
  await mount("#/settings/overview");
  const nav = within(screen.getByRole("navigation", { name: "Settings sections" }));
  const firstSeparator = nav.getAllByRole("separator")[0]!;
  const youLinks = nav.getAllByRole("link").filter((link) => (link.compareDocumentPosition(firstSeparator) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0);
  expect(youLinks.map((link) => link.textContent)).toEqual(["Appearance", "Today's log", "Overview"]);
  expect(nav.getByRole("link", { name: "Overview" }).getAttribute("href")).toMatch(/#\/settings\/overview$/);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Overview");
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);
  cleanup();

  await mount("#/settings/overview", fleet(undefined, null, false, { get: () => new Response("not found", { status: 404 }) }));
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);
  cleanup();

  await mount("#/settings/overview", fleet(undefined, null, false, { mergedRows: 20 }));
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "true"], ["All", "false"]]);
});

test("pressing All on Overview sends PUT /prefs with merged_rows all and a refused write reports the failure in a toast", async () => {
  localStorage.setItem(tokenKey(addressOf(ORIGIN)), "machine-token");
  const view = await mount("#/settings/overview");
  await click(mergedRows().getByRole("button", { name: "All" }));
  expect(view.puts).toEqual([{ body: { merged_rows: "all" }, authorization: "Bearer machine-token" }]);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "false"], ["All", "true"]]);
  for (const tab of ["Appearance", "Overview"]) await openTab(tab);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "false"], ["All", "true"]]);
  cleanup();

  const refused = fleet(undefined, null, false, { put: () => Response.json({ error: "actions are off" }, { status: 404 }) });
  await mount("#/settings/overview", refused);
  await click(mergedRows().getByRole("button", { name: "All" }));
  expect(refused.puts.map((put) => put.body)).toEqual([{ merged_rows: "all" }]);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "false"], ["All", "true"]]);
  expect(document.querySelector("[data-toast]")?.textContent).toBe("Merged rows not saved: actions are off");
});

test("a save before the first successful GET reconciles the prefs cache with the full document returned by PUT /prefs", async () => {
  await mount("#/settings/log", fleet(undefined, null, false, {
    mergedRows: 20,
    get: () => new Response("unavailable", { status: 503 }),
  }));
  await click(box("Verdicts"));
  await openTab("Overview");
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "true"], ["All", "false"]]);
  cleanup();

  const savedDayLog: DayLogPrefs = { preset: "manual", items: { verdicts: true }, projects: {} };
  let finishGet: (response: Response) => void = () => {};
  const slow = fleet(undefined, savedDayLog, false, {
    get: () => new Promise((resolve) => { finishGet = resolve; }),
  });
  await mount("#/settings/overview", slow);
  await click(mergedRows().getByRole("button", { name: "All" }));
  expect(slow.puts.map((put) => put.body)).toEqual([{ merged_rows: "all" }]);
  await act(async () => {
    finishGet(Response.json({ day_log: null, merged_rows: 20, updated_ms: null }));
    await settle();
  });
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "false"], ["All", "true"]]);
  await openTab("Today's log");
  expect(pressed()).toEqual(["Manual"]);
  expect(box("Verdicts").checked).toBe(true);
});

test("a refused Merged rows write clears its failed optimistic value so reopening Overview shows the stored count and lets the user retry", async () => {
  let refuse = true;
  const source = fleet(undefined, null, false, {
    mergedRows: 20,
    put: () => (refuse ? Response.json({ error: "actions are off" }, { status: 404 }) : undefined),
  });
  await mount("#/settings/overview", source);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "true"], ["All", "false"]]);

  await click(mergedRows().getByRole("button", { name: "All" }));
  expect(document.querySelector("[data-toast]")?.textContent).toBe("Merged rows not saved: actions are off");
  refuse = false;
  for (const tab of ["Appearance", "Overview"]) await openTab(tab);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "true"], ["All", "false"]]);

  await click(mergedRows().getByRole("button", { name: "All" }));
  expect(source.puts.map((put) => put.body)).toEqual([{ merged_rows: "all" }, { merged_rows: "all" }]);
  for (const tab of ["Appearance", "Overview"]) await openTab(tab);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "false"], ["All", "true"]]);
});

test("a daemon prefs read error leaves fallback 10 writable and recovers the stored count when Overview reopens", async () => {
  let unreadable = true;
  const unreadableResponse = () => Response.json({ day_log: null, merged_rows: null, updated_ms: null, error: "console-prefs.json: unreadable" });
  const recovery = fleet(undefined, null, false, {
    mergedRows: 20,
    get: () => (unreadable ? unreadableResponse() : undefined),
  });
  await mount("#/settings/overview", recovery);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);
  unreadable = false;
  for (const tab of ["Appearance", "Overview"]) await openTab(tab);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "true"], ["All", "false"]]);
  cleanup();

  const writable = fleet(undefined, null, false, { mergedRows: 20, get: unreadableResponse });
  await mount("#/settings/overview", writable);
  await click(mergedRows().getByRole("button", { name: "10" }));
  expect(writable.puts.map((put) => put.body)).toEqual([{ merged_rows: 10 }]);
});

test("a refused Today's log edit does not override a fresh daemon read after prefs cache eviction", async () => {
  let refuse = true;
  const savedDayLog: DayLogPrefs = { preset: "manual", items: { verdicts: true }, projects: {} };
  const view = await mount("#/settings/log", fleet(undefined, savedDayLog, false, {
    put: () => (refuse ? Response.json({ error: "actions are off" }, { status: 404 }) : undefined),
  }));
  expect(pressed()).toEqual(["Manual"]);
  expect(box("Verdicts").checked).toBe(true);

  await click(screen.getByRole("button", { name: "Everything" }));
  expect(document.querySelector("[data-toast]")?.textContent).toBe("Today's log filter not saved: actions are off");
  expect(pressed()).toEqual(["Everything"]);
  await openTab("Appearance");
  view.evictPrefs();
  refuse = false;
  await openTab("Today's log");
  expect(pressed()).toEqual(["Manual"]);
  expect(box("Verdicts").checked).toBe(true);

  await click(screen.getByRole("button", { name: "Everything" }));
  expect(view.puts.map((put) => (put.body as { day_log: DayLogPrefs }).day_log.preset)).toEqual(["everything", "everything"]);
  expect(pressed()).toEqual(["Everything"]);
});

test("opening Overview revalidates cached prefs from the dashboard to show a newer count saved on the host", async () => {
  const source = fleet(undefined, { preset: "manual", items: { verdicts: true }, projects: {} }, false, { mergedRows: 10 });
  await mount("#/", source);
  expect(screen.getByText("review round 2: approve")).toBeTruthy();
  source.setMergedRows(20);
  await click(screen.getByRole("link", { name: "Settings" }));
  await openTab("Overview");
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "false"], ["20", "true"], ["All", "false"]]);
});

test("clicking 10 when GET /prefs succeeds with merged_rows unset persists 10 to the host", async () => {
  const view = await mount("#/settings/overview");
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);

  await click(mergedRows().getByRole("button", { name: "10" }));
  expect(view.puts.map((put) => put.body)).toEqual([{ merged_rows: 10 }]);

  await click(mergedRows().getByRole("button", { name: "10" }));
  expect(view.puts).toHaveLength(1);
});

test("a refused Today's log edit after a failed prefs read stays on the dashboard while unreadable and clears once readable or evicted", async () => {
  let readable = false;
  const source = fleet(undefined, EVERYTHING, false, {
    get: () => (readable ? undefined : new Response("unavailable", { status: 503 })),
    put: () => Response.json({ error: "actions are off" }, { status: 404 }),
  });
  await mount("#/settings/log", source);
  await click(box("Verdicts"));
  expect(document.querySelector("[data-toast]")?.textContent).toBe("Today's log filter not saved: actions are off");
  expect(box("Verdicts").checked).toBe(true);

  await click(backLink());
  expect(screen.getByText("review round 2: approve")).toBeTruthy();

  readable = true;
  await click(screen.getByRole("link", { name: "Settings" }));
  await openTab("Today's log");
  expect(pressed()).toEqual(["Everything"]);
  expect(box("PR opened").checked).toBe(true);
  cleanup();

  const evicted = await mount("#/settings/log", fleet(undefined, null, false, {
    get: () => new Response("unavailable", { status: 503 }),
    put: () => Response.json({ error: "actions are off" }, { status: 404 }),
  }));
  await click(box("Verdicts"));
  await openTab("Appearance");
  evicted.evictPrefs();
  await openTab("Today's log");
  expect(pressed()).toEqual(["Highlights"]);
  expect(box("Verdicts").checked).toBe(false);
});

test("clicking the loading default 10 during a slow first GET sends PUT /prefs and outlives the daemon's slower answer of 20", async () => {
  let finishGet: (response: Response) => void = () => {};
  const source = fleet(undefined, null, false, {
    mergedRows: 20,
    get: () => new Promise((resolve) => { finishGet = resolve; }),
  });
  await mount("#/settings/overview", source);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);

  await click(mergedRows().getByRole("button", { name: "10" }));
  expect(source.puts.map((put) => put.body)).toEqual([{ merged_rows: 10 }]);
  await act(async () => {
    finishGet(Response.json({ day_log: null, merged_rows: 20, updated_ms: null }));
    await settle();
  });
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);
  for (const tab of ["Appearance", "Overview"]) await openTab(tab);
  expect(mergedRowsPressed()).toEqual([["5", "false"], ["10", "true"], ["20", "false"], ["All", "false"]]);
});
