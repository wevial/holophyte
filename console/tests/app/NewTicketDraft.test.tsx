import { afterAll, afterEach, beforeAll, beforeEach, expect, setSystemTime, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { Board, Status, TicketDetail } from "../../src/lib/contract.gen";
import type { Fetch } from "../../src/lib/poll";
import { consoleQueryClient } from "../../src/app/fleet";
import { ConsoleApp } from "../../src/app/router";
import { fakeFetch } from "../actionFakes";
import { fakeDeps, peersFetch, settle } from "../harness";
import { DEMO, NOW, SERVE, WRITER } from "./needsFleet";

const working = (await Bun.file(new URL("status.json", SERVE)).json()) as Status;
const board = (await Bun.file(new URL("board.json", SERVE)).json()) as Board;
const detail = (await Bun.file(new URL("ticket.json", SERVE)).json()) as TicketDetail;
const title = "Steer notes show on the run detail card";
const key = "holo.newTicket.demo";
const values = {
  Title: title,
  Summary: "The run page lists each steer note.",
  What: "Show the notes beside the run.",
  Why: "Keep the operator informed.",
  How: "Read the run's notes.",
  "In scope": "The run card\nIts styles",
  "Out of scope": "Editing notes",
  "Verify commands": "ruff check .\nbun --cwd=console test",
  "Implementation notes": "Use the existing notes query.\nKeep the existing ordering.",
};

function fleet(answer: Fetch = async () => new Response(null, { status: 500 })): Fetch {
  const daemon = (project: string) => ({
    status: { ...working, project: `/srv/dev/${project}`, actions: true, runs: [], queued: [], now: NOW },
    attention: { level: "none", now: NOW, project: `/srv/dev/${project}`, items: [] },
  });
  const polls = peersFetch(DEMO, { [DEMO]: daemon("demo"), [WRITER]: daemon("relos") });
  return async (url, init) => {
    if (url === `${DEMO}/tickets`) return answer(url, init);
    if (url === `${DEMO}/board` || url === `${WRITER}/board`) return Response.json({ ...board, editable: true });
    if (url === `${DEMO}/tickets/DEMO-12`) return Response.json({ ...detail, ticket: "DEMO-12", title });
    return polls(url);
  };
}

async function flush() {
  for (let round = 0; round < 4; round += 1) await act(settle);
}

async function mount(project = "demo", fetch: Fetch = fleet()) {
  window.location.hash = `#/tickets/${project}/new`;
  const fake = fakeDeps(fetch);
  fake.clock.now = NOW;
  render(<QueryClientProvider client={consoleQueryClient()}><ConsoleApp base={DEMO} pollDeps={fake.deps} /></QueryClientProvider>);
  await flush();
}

async function press(name: string) {
  await act(async () => void fireEvent.click(screen.getByRole("button", { name })));
  await flush();
}

async function pickProject(name: string) {
  await act(async () => void fireEvent.click(screen.getByLabelText("Project", { selector: "button" })));
  await flush();
  await act(async () => void fireEvent.click(within(screen.getByRole("listbox", { name: "Project" })).getByRole("option", { name })));
  await flush();
}

async function fill() {
  for (const [name, value] of Object.entries(values)) {
    await act(async () => void fireEvent.change(screen.getByRole("textbox", { name }), { target: { value } }));
  }
  await press("P1");
}

/** What the boxes a major UI change adds, and the evidence row, are filled with. */
const extras = {
  "Mock-up link": "https://claude.ai/artifact/abc123",
  "What was approved": "the defaults",
  Boards: "https://media.example/b.png",
  "E1 File": "01-notes.png",
  "E1 State": "the run page with its notes",
};

async function type(name: string, value: string) {
  await act(async () => void fireEvent.change(screen.getByRole("textbox", { name }), { target: { value } }));
}

const picker = (name: string) => screen.getByLabelText(name, { selector: "button" });
async function choose(name: string, option: string) {
  await act(async () => void fireEvent.click(picker(name)));
  await flush();
  await act(async () => void fireEvent.click(within(screen.getByRole("listbox", { name })).getByRole("option", { name: option })));
  await flush();
}

const estimate = () => screen.getByRole("spinbutton", { name: "Estimate" }) as HTMLInputElement;
/** Types the estimate and leaves its box, as a click on any button does. */
async function typeEstimate(minutes: string) {
  await act(async () => void fireEvent.change(estimate(), { target: { value: minutes } }));
  await act(async () => void fireEvent.blur(estimate()));
}
const approvedOn = () => screen.getByLabelText("Approved on") as HTMLInputElement;

async function fillEveryField(typed: Record<string, string>, minutes = "45") {
  await press("P1");
  await choose("UI change", "Major");
  await choose("Blast radius", "High");
  await press("+ Add a state");
  for (const [name, value] of Object.entries({ ...extras, ...typed })) await type(name, value);
  await typeEstimate(minutes);
  await act(async () => void fireEvent.change(approvedOn(), { target: { value: "2026-10-19" } }));
  await type("Depends on", "DEMO-9");
  await press("Add");
}

function expectEveryField(typed: Record<string, string>, minutes = "45") {
  for (const [name, value] of Object.entries({ ...extras, ...typed })) expect((screen.getByRole("textbox", { name }) as HTMLInputElement).value).toBe(value);
  expect(screen.getByRole("button", { name: "P1" }).getAttribute("aria-pressed")).toBe("true");
  expect(picker("UI change").textContent).toBe("Major");
  expect(picker("Blast radius").textContent).toBe("High");
  expect(estimate().value).toBe(minutes);
  expect(approvedOn().value).toBe("2026-10-19");
  expect(screen.getByRole("button", { name: "Remove DEMO-9" })).toBeTruthy();
}

function expectBlank() {
  for (const name of Object.keys(values)) expect((screen.getByRole("textbox", { name }) as HTMLInputElement).value).toBe("");
  expect(screen.getByRole("button", { name: "P2" }).getAttribute("aria-pressed")).toBe("true");
  expect(screen.queryByText(/^Draft from .* restored\.$/)).toBeNull();
  expect((screen.getByRole("button", { name: "Save draft" }) as HTMLButtonElement).disabled).toBe(true);
}

const happyDOM = (window as unknown as { happyDOM: { setURL: (url: string) => void } }).happyDOM;
const storage = globalThis.localStorage;
beforeAll(() => happyDOM.setURL(`${DEMO}/`));
afterAll(() => happyDOM.setURL("about:blank"));
beforeEach(() => { sessionStorage.clear(); storage.clear(); });
afterEach(() => {
  cleanup();
  setSystemTime();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage });
  window.location.hash = "";
});

test("Save draft restores every field, P1 and the saved time only in its project after reopening", async () => {
  await mount();
  expectBlank();
  await fill();
  const beforeSave = Date.now();
  await press("Save draft");
  const afterSave = Date.now();
  expect(document.querySelector("[data-toast]")?.textContent).toBe("Draft kept in this browser.");
  const draft = JSON.parse(storage.getItem(key)!) as { savedAt: number };
  expect(draft.savedAt).toBeGreaterThanOrEqual(beforeSave);
  expect(draft.savedAt).toBeLessThanOrEqual(afterSave);
  cleanup();
  await mount("relos");
  expectBlank();
  cleanup();
  await mount();
  for (const [name, value] of Object.entries(values)) expect((screen.getByRole("textbox", { name }) as HTMLInputElement).value).toBe(value);
  expect(screen.getByRole("button", { name: "P1" }).getAttribute("aria-pressed")).toBe("true");
  const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", hour12: false }).format(draft.savedAt);
  expect(screen.getByText(`Draft from ${time} restored.`)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Start over" })).toBeTruthy();
});

test("Save draft stays disabled on a blank form with None selected until text is entered", async () => {
  await mount();
  expectBlank();
  await press("None");
  const save = screen.getByRole("button", { name: "Save draft" }) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  await act(async () => void fireEvent.change(screen.getByRole("textbox", { name: "Title" }), { target: { value: title } }));
  expect(save.disabled).toBe(false);
});

test("Save draft stays disabled on a restored blank draft with null priority until text is entered", async () => {
  storage.setItem(key, JSON.stringify({ body: "", priority: null, savedAt: NOW }));
  await mount();
  expect(screen.getByText(/^Draft from .* restored\.$/)).toBeTruthy();
  const save = screen.getByRole("button", { name: "Save draft" }) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  await act(async () => void fireEvent.change(screen.getByRole("textbox", { name: "Title" }), { target: { value: title } }));
  expect(save.disabled).toBe(false);
});

test("picking a project in the Project picker restores its saved draft, and picking a project without one clears fields and priority", async () => {
  await mount();
  await fill();
  await press("Save draft");
  await pickProject("relos");
  expect(window.location.hash).toBe("#/tickets/relos/new");
  expectBlank();
  await pickProject("demo");
  expect(window.location.hash).toBe("#/tickets/demo/new");
  for (const [name, value] of Object.entries(values)) expect((screen.getByRole("textbox", { name }) as HTMLInputElement).value).toBe(value);
  expect(screen.getByRole("button", { name: "P1" }).getAttribute("aria-pressed")).toBe("true");
  expect(screen.getByText(/^Draft from .* restored\.$/)).toBeTruthy();
  await pickProject("relos");
  expect(window.location.hash).toBe("#/tickets/relos/new");
  expectBlank();
});

test("Save draft preserves paragraphs and fenced field labels across repeated saves", async () => {
  const prose = {
    What: "Show the notes.\n\nPreserve their order.",
    Why: "Keep the operator informed.\n\n- Show progress\n- Keep context\n\n   ~~~~markdown\n**What:** example\n~~~\n**How:** still fenced\n   ~~~~\nAfter the example.",
    How: "Read the notes.\n\n1. Fetch the record\n2. Render each note\n\n````markdown\n**Why:** example\n```\n**UI change:** still fenced\n## Example heading\n````\nAfter the example.",
  };
  await mount();
  for (const [name, value] of Object.entries(prose)) {
    await act(async () => void fireEvent.change(screen.getByRole("textbox", { name }), { target: { value } }));
  }
  for (let save = 0; save < 2; save += 1) {
    await press("Save draft");
    cleanup();
    await mount();
    for (const [name, value] of Object.entries(prose)) {
      expect((screen.getByRole("textbox", { name }) as HTMLTextAreaElement).value).toBe(value);
    }
  }
});

test.each(["What", "Why", "How"].flatMap(name => ["```", "~~~"].map(fence => [name, fence] as const)))("Save draft restores every field when %s starts with a %s code block", async (name, fence) => {
  const typed = { ...values, AC1: "Each note shows.", [name]: `${fence}sh\nholo notes\n${fence}\nRun it once.\n\nThen read the output.` };
  await mount();
  await fillEveryField(typed);
  for (let save = 0; save < 2; save += 1) {
    await press("Save draft");
    cleanup();
    await mount();
    expectEveryField(typed);
  }
});

test("a draft stored with its opening fences on the label lines restores every field", async () => {
  const typed = {
    ...values,
    What: "```sh\nholo notes\n```\nShow them.",
    Why: "~~~\nlost note\n~~~",
    How: "```ts\nread();\n```\n\nThen render.",
    AC1: "Each note shows.",
  };
  const body = `+++
ui_change = "major"
blast_radius = "high"
estimate = 45
depends_on = ["DEMO-9"]

[mockup]
url = "https://claude.ai/artifact/abc123"
approved = 2026-10-19
note = "the defaults"

[[mockup.boards]]
url = "https://media.example/b.png"

[[evidence]]
file = "01-notes.png"
state = "the run page with its notes"
+++
# ${title}

## Summary

The run page lists each steer note.


## What / Why / How

**What:** \`\`\`sh
holo notes
\`\`\`
Show them.

**Why:** 

**How:**

**Why:** ~~~
lost note
~~~

**How:** \`\`\`ts
read();
\`\`\`

Then render. 

## In scope

- The run card
- Its styles



- 

## Out of scope

- Editing notes

- 

## Acceptance criteria

- [ ] Each note shows.


## Verify command(s)

\`\`\`
ruff check .
bun --cwd=console test
\`\`\`

## Implementation notes

- Use the existing notes query.
- Keep the existing ordering. 

## Open questions

- None  
`;
  storage.setItem(key, JSON.stringify({ body, priority: 1, savedAt: NOW }));
  await mount();
  expectEveryField(typed);
});

const unclosed = "Run this:\n\n```sh\nholo notes\n\nThen read the output.";
const scoped = "Two parts.\n\n## In scope\n\n- Typed in the prose\n\n## Details\nKeep this.";
const structured = ["Summary", "How"].flatMap(name => [[name, "a code block never closed", unclosed], [name, "its own In scope heading", scoped]] as const);

test.each(structured)("Save draft restores every field as typed when %s holds %s", async (name, _holds, text) => {
  const typed = { ...values, AC1: "Each note shows.", [name]: text };
  await mount();
  await fillEveryField(typed, "47");
  for (let save = 0; save < 2; save += 1) {
    await act(async () => void fireEvent.blur(estimate()));
    await press("Save draft");
    cleanup();
    await mount();
    expectEveryField(typed, "47");
  }
});

test.each(structured)("a reopened draft files the body composed before it was saved when %s holds %s", async (name, _holds, text) => {
  const answer = fakeFetch(() => Response.json({ problems: ["Complete the ticket"] }, { status: 422 }));
  await mount("demo", fleet(answer.fetchImpl));
  await fillEveryField({ ...values, AC1: "Each note shows.", [name]: text }, "47");
  await press("File ticket");
  await press("Save draft");
  cleanup();
  await mount("demo", fleet(answer.fetchImpl));
  await press("File ticket");
  expect(answer.seen).toHaveLength(2);
  const [composed, reopened] = answer.seen.map(each => (each.body as { body: string }).body);
  expect(composed).toContain(text);
  expect(composed).toContain("estimate = 45\n");
  expect(reopened).toBe(composed!);
});

test("Save draft keeps a cleared estimate empty", async () => {
  await mount();
  await type("Title", title);
  await typeEstimate("");
  await press("Save draft");
  cleanup();
  await mount();
  expect(estimate().value).toBe("");
});

test("Save draft keeps the estimate the step buttons set over the one typed before them", async () => {
  await mount();
  await typeEstimate("47");
  await press("Increase estimate");
  await press("Decrease estimate");
  await press("Save draft");
  cleanup();
  await mount();
  expect(estimate().value).toBe("45");
});

test("Save draft restores a major UI change's mock-up, the evidence and the dependency boxes as entered", async () => {
  const typed = {
    ...values,
    AC1: "Each note shows.",
    "Mock-up link": "https://claude.ai/artifact/abc123 ",
    "What was approved": "the \"compact\" defaults ",
    Boards: "https://media.example/b.png\n\n  https://media.example/c.png\n",
    "E1 State": "",
  };
  await mount();
  await fillEveryField(typed);
  await type("Depends on", "demo-1");
  await press("Save draft");
  cleanup();
  await mount();
  expectEveryField(typed);
  expect((screen.getByRole("textbox", { name: "Depends on" }) as HTMLInputElement).value).toBe("demo-1");
});

const noon = (day: string) => setSystemTime(new Date(`${day}T12:00:00Z`));

test("an approval date never entered is the day a reopened draft becomes a major change, and a major draft keeps its own", async () => {
  noon("2026-10-19");
  await mount();
  await fill();
  noon("2026-10-20");
  await press("Save draft");
  cleanup();
  noon("2026-10-21");
  await mount();
  await choose("UI change", "Major");
  expect(approvedOn().value).toBe("2026-10-21");
  await press("Save draft");
  cleanup();
  noon("2026-10-22");
  await mount();
  expect(approvedOn().value).toBe("2026-10-21");
});

test("an approval date entered on the day of saving is kept when the change is minor until a later day", async () => {
  noon("2026-10-19");
  await mount();
  await fill();
  await choose("UI change", "Major");
  for (const day of ["2026-10-18", "2026-10-19"]) await act(async () => void fireEvent.change(approvedOn(), { target: { value: day } }));
  await choose("UI change", "Minor");
  await press("Save draft");
  cleanup();
  noon("2026-10-20");
  await mount();
  await choose("UI change", "Major");
  expect(approvedOn().value).toBe("2026-10-19");
});

test("an estimate typed in exponent form reopens as typed and files the same body", async () => {
  const typed = { ...values, AC1: "Each note shows.", Summary: unclosed };
  const answer = fakeFetch(() => Response.json({ problems: ["Complete the ticket"] }, { status: 422 }));
  await mount("demo", fleet(answer.fetchImpl));
  await fillEveryField(typed, "4.e1");
  await press("File ticket");
  await press("Save draft");
  cleanup();
  await mount("demo", fleet(answer.fetchImpl));
  expectEveryField(typed, "4.e1");
  await press("File ticket");
  const [composed, reopened] = answer.seen.map(each => (each.body as { body: string }).body);
  expect(composed).toContain("estimate = 40\n");
  expect(reopened).toBe(composed!);
});

test.each(["TBD", "0000001-01-01", "10000-10-19"])("edits to a body-only draft approved %s survive saving it again", async approved => {
  const body = `+++\nui_change = "major"\nestimate = 30\ndepends_on = []\n\n[mockup]\nurl = "https://claude.ai/artifact/abc123"\napproved = "${approved}"\n+++\n# ${title}\n\n## Summary\n\nThe run page lists each steer note.\n\n## What / Why / How\n\n**What:** Show the notes.\n\n## In scope\n\n- The run card\n`;
  storage.setItem(key, JSON.stringify({ body, priority: 2, savedAt: NOW }));
  await mount();
  await type("Summary", scoped);
  await type("Depends on", "demo-1");
  await press("Save draft");
  cleanup();
  const answer = fakeFetch(() => Response.json({ problems: ["Complete the ticket"] }, { status: 422 }));
  await mount("demo", fleet(answer.fetchImpl));
  for (const [name, value] of Object.entries({ Title: title, Summary: scoped, "In scope": "The run card", "Depends on": "demo-1" })) {
    expect((screen.getByRole("textbox", { name }) as HTMLInputElement).value).toBe(value);
  }
  await press("File ticket");
  expect((answer.seen[0]!.body as { body: string }).body).toContain(`approved = "${approved}"\n`);
});

test("a draft whose stored values are missing or malformed is read from its body", async () => {
  const typed = { ...values, AC1: "Each note shows." };
  await mount();
  await fillEveryField(typed);
  await type("Depends on", "demo-1");
  await press("Save draft");
  const { entered, ...draft } = JSON.parse(storage.getItem(key)!) as { entered: { values: Record<string, string> } };
  // The body holds no text left in the Depends on box, so the box tells which of the two was read.
  const expectRead = async (stored: unknown, dependency: string) => {
    cleanup();
    storage.setItem(key, JSON.stringify({ ...draft, entered: stored }));
    await mount();
    expectEveryField(typed);
    expect((screen.getByRole("textbox", { name: "Depends on" }) as HTMLInputElement).value).toBe(dependency);
  };
  await expectRead(entered, "demo-1");
  for (const stored of [
    undefined, null, "text",
    { ...entered, values: { ...entered.values, how: undefined } },
    { ...entered, values: { ...entered.values, title: "Bad\nTitle" } },
    { ...entered, criteria: [] },
    { ...entered, evidence: [{ file: 1, state: "" }] },
    ...["soon", "Infinity"].map(estimate => ({ ...entered, estimate })),
    ...["2026-02-30", "0000-01-01"].map(approved => ({ ...entered, approved })),
  ]) await expectRead(stored, "");
});

test("Save draft preserves Markdown headings in prose across repeated saves", async () => {
  const prose = {
    What: "Plan\n\n## Details\nKeep this",
    Why: "Reason\n\n## Context\nKeep the rationale",
    How: "Method\n\n## Steps\nKeep the instructions",
  };
  await mount();
  for (const [name, value] of Object.entries(prose)) {
    await act(async () => void fireEvent.change(screen.getByRole("textbox", { name }), { target: { value } }));
  }
  for (let save = 0; save < 2; save += 1) {
    await press("Save draft");
    cleanup();
    await mount();
    for (const [name, value] of Object.entries(prose)) {
      expect((screen.getByRole("textbox", { name }) as HTMLTextAreaElement).value).toBe(value);
    }
  }
});

test("Start over clears a restored draft and leaves a blank form on the next opening", async () => {
  await mount();
  await fill();
  await press("Save draft");
  cleanup();
  await mount();
  expect(screen.getByText(/^Draft from .* restored\.$/)).toBeTruthy();
  await press("Start over");
  expectBlank();
  expect(storage.getItem(key)).toBeNull();
  cleanup();
  await mount();
  expectBlank();
});

test("a 201 filing removes a restored draft so opening New ticket again is blank", async () => {
  await mount();
  await fill();
  await press("Save draft");
  cleanup();
  const answer = fakeFetch(() => Response.json({ ticket: "DEMO-12", revision: 1 }, { status: 201 }));
  await mount("demo", fleet(answer.fetchImpl));
  expect(screen.getByText(/^Draft from .* restored\.$/)).toBeTruthy();
  await press("File ticket");
  expect(answer.seen).toHaveLength(1);
  expect(answer.seen[0]!.body).toMatchObject({ priority: 1, column: "backlog" });
  expect(window.location.hash).toBe("#/tickets/demo/DEMO-12");
  expect(storage.getItem(key)).toBeNull();
  cleanup();
  await mount();
  expectBlank();
});

test("blocked browser storage opens blank, explains Save draft failure and still files a ticket", async () => {
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: () => { throw new Error("Site data blocked"); },
      setItem: () => { throw new Error("Site data blocked"); },
      removeItem: () => { throw new Error("Site data blocked"); },
    },
  });
  const answer = fakeFetch(() => Response.json({ ticket: "DEMO-12", revision: 1 }, { status: 201 }));
  await mount("demo", fleet(answer.fetchImpl));
  expectBlank();
  await fill();
  await press("Save draft");
  expect(document.querySelector("[data-toast]")?.textContent).toBe("This browser keeps no drafts.");
  expect((screen.getByRole("textbox", { name: "Title" }) as HTMLInputElement).value).toBe(title);
  await press("File ticket");
  expect(answer.seen).toHaveLength(1);
  expect([answer.seen[0]!.url, answer.seen[0]!.method]).toEqual([`${DEMO}/tickets`, "POST"]);
  expect((answer.seen[0]!.body as { body: string }).body).toContain(`# ${title}\n`);
  expect(document.querySelector("[data-toast]")?.textContent).toBe("Filed DEMO-12 in demo Backlog.");
  expect(window.location.hash).toBe("#/tickets/demo/DEMO-12");
});

test("a draft saved before the header restores its Mock-up approval into Approved on and What was approved", async () => {
  const body = `# ${title}\n\n## Summary\n\nThe run page lists each steer note.\n\n## What / Why / How\n\n**What:** Show the notes.\n\n**UI change:** major\n\n**How:** Read the notes.\n\n## Mock-up\n\nhttps://claude.ai/artifact/abc123\n\nApproved 2026-10-19: the defaults\n`;
  storage.setItem(key, JSON.stringify({ body, priority: 2, savedAt: NOW }));
  const answer = fakeFetch(() => Response.json({ problems: ["Complete the ticket"] }, { status: 422 }));
  await mount("demo", fleet(answer.fetchImpl));
  expect((screen.getByLabelText("Approved on") as HTMLInputElement).value).toBe("2026-10-19");
  expect((screen.getByRole("textbox", { name: "What was approved" }) as HTMLInputElement).value).toBe("the defaults");
  await press("File ticket");
  const posted = (answer.seen[0]!.body as { body: string }).body;
  expect(posted.match(/^(?:url|approved|note) = .*$/gm)).toEqual(['url = "https://claude.ai/artifact/abc123"', "approved = 2026-10-19", 'note = "the defaults"']);
});
