import { expect, test } from "bun:test";
import { composeEdit, loadEdit } from "../../src/app/ticketEdit";
import type { Evidence } from "../../src/app/ticketForm";
import { HeaderDate, readHeader, withEntries, withEntryKey, withKey, type Table } from "../../src/app/ticketHeader";

const NOTE_LINE = String.raw`note = "the \"Open preview\" link \\ kept"`;
const SOURCE = `ui_change = "major" # the preview pane
estimate = 45
depends_on = [
  "HOLO-1", "HOLO-2",
]

[mockup]
url = 'https://claude.ai/artifact/abc123'
approved = 2026-10-19
${NOTE_LINE}

[[mockup.boards]]
url = "https://media.example/row.png"
caption = "Row, Dawn"

[[evidence]]
file = "01-row.png"
state = "the row at dawn"

[[evidence]]
file = "02-flow.webm"
state = "opening the preview"
`;

test("the reader gives escaped and literal strings, a multi-line array with a trailing comma, a date, board captions and evidence entries in order", () => {
  expect(readHeader(SOURCE)).toEqual({
    ui_change: "major",
    estimate: 45,
    depends_on: ["HOLO-1", "HOLO-2"],
    mockup: {
      url: "https://claude.ai/artifact/abc123",
      approved: new HeaderDate("2026-10-19"),
      note: 'the "Open preview" link \\ kept',
      boards: [{ url: "https://media.example/row.png", caption: "Row, Dawn" }],
    },
    evidence: [
      { file: "01-row.png", state: "the row at dawn" },
      { file: "02-flow.webm", state: "opening the preview" },
    ],
  });
});

test("a note read back is written as the same line, after approved when the table lacks it", () => {
  const note = (readHeader(SOURCE).mockup as Table).note as string;
  expect(withKey(SOURCE.replace(`${NOTE_LINE}\n`, ""), "mockup", "note", note)).toBe(SOURCE);
});

test("rewriting a key keeps the comment at the end of its line and every other line", () => {
  expect(withKey(SOURCE, "", "ui_change", "minor")).toBe(SOURCE.replace('ui_change = "major" # the preview pane', 'ui_change = "minor" # the preview pane'));
});

test("a [__proto__] table is read as the header's own table and leaves other headers without its keys", () => {
  const header = readHeader("[__proto__]\nestimate = 65\n");
  expect(Object.keys(header)).toEqual(["__proto__"]);
  expect(readHeader('ui_change = "none"\n').estimate).toBeUndefined();
  expect(({} as Record<string, unknown>).estimate).toBeUndefined();
});

test("setting a key whose value the reader cannot read replaces its line, keeping its comment, instead of adding a second key", () => {
  const source = 'ui_change = "none"\nestimate = 25.0 # rounded\ndepends_on = []\n';
  expect(readHeader(source).estimate).toBeUndefined();
  expect(withKey(source, "", "estimate", 30)).toBe('ui_change = "none"\nestimate = 30 # rounded\ndepends_on = []\n');
  expect(withKey('note = "a # b\', c\n', "", "note", "d")).toBe('note = "d"\n');
  const trailing = 'estimate = 45 min\n';
  expect(readHeader(trailing).estimate).toBeUndefined();
  expect(withKey(trailing, "", "estimate", 45)).toBe("estimate = 45\n");
});

test("editing a multi-line array keeps its comment rows and the rows of items that stay", () => {
  const source = 'depends_on = [ # blockers\n  "HOLO-1", # the store\n  # HOLO-3 lands after review\n  "HOLO-2" # the board\n]\nestimate = 30\n';
  expect(withKey(source, "", "depends_on", ["HOLO-1", "HOLO-2", "HOLO-9"])).toBe(
    'depends_on = [ # blockers\n  "HOLO-1", # the store\n  # HOLO-3 lands after review\n  "HOLO-2", # the board\n  "HOLO-9",\n]\nestimate = 30\n');
  expect(withKey(source, "", "depends_on", ["HOLO-2"])).toBe(
    'depends_on = [ # blockers\n  # HOLO-3 lands after review\n  "HOLO-2" # the board\n]\nestimate = 30\n');
});

test("removing an item whose comma sits on a later row drops that comma and keeps the comment rows", () => {
  const source = '\tdepends_on = [\n\t\t"HOLO-1"\n\t\t# comment\n\t\t,\n\t]\n';
  const removed = withKey(source, "", "depends_on", []);
  expect(removed).toBe('\tdepends_on = [\n\t\t# comment\n\t]\n');
  expect(Bun.TOML.parse(removed)).toEqual({ depends_on: [] });
  const leading = 'depends_on = [\n  "HOLO-1"\n  , "HOLO-2" # the board\n]\n';
  const swapped = withKey(leading, "", "depends_on", ["HOLO-1", "HOLO-9"]);
  expect(Bun.TOML.parse(swapped)).toEqual({ depends_on: ["HOLO-1", "HOLO-9"] });
  expect(Bun.TOML.parse(withKey(leading, "", "depends_on", ["HOLO-2"]))).toEqual({ depends_on: ["HOLO-2"] });
});

test("removing the item whose comma opens the next row and adding another puts the new separator before that row's comment", () => {
  const source = 'depends_on = [\n  "HOLO-1"\n  , "HOLO-2"# board\n]\n';
  const swapped = withKey(source, "", "depends_on", ["HOLO-2", "HOLO-9"]);
  expect(swapped).toBe('depends_on = [\n   "HOLO-2",# board\n  "HOLO-9",\n]\n');
  expect(Bun.TOML.parse(swapped)).toEqual({ depends_on: ["HOLO-2", "HOLO-9"] });
});

test("adding an item to an array whose trailing comma shares the closing row moves that comma onto the item before it", () => {
  const source = '  depends_on = [\n    "HOLO-1"\n    # comment\n  , ]\n';
  const added = withKey(source, "", "depends_on", ["HOLO-1", "HOLO-9"]);
  expect(added).toBe('  depends_on = [\n    "HOLO-1",\n    # comment\n    "HOLO-9",\n   ]\n');
  expect(Bun.TOML.parse(added)).toEqual({ depends_on: ["HOLO-1", "HOLO-9"] });
});

test("removing an item between two kept items in a leading-comma array keeps them separated and the comment row", () => {
  const source = 'depends_on = [\n  "HOLO-1"\n  , "HOLO-2",\n  # keep this comment\n  "HOLO-3",\n]\n';
  const removed = withKey(source, "", "depends_on", ["HOLO-1", "HOLO-3"]);
  expect(removed).toContain("  # keep this comment\n");
  expect(Bun.TOML.parse(removed)).toEqual({ depends_on: ["HOLO-1", "HOLO-3"] });
});

const REPEATED = `estimate = 20 # first guess
ui_change = "none"
# after the spike
estimate = 40 # second guess
depends_on = []
`;

test("setting a repeated key writes the new value on its last line, keeping that line's comment, and drops its other lines", () => {
  const written = withKey(REPEATED, "", "estimate", 60);
  expect(written).toBe('ui_change = "none"\n# after the spike\nestimate = 60 # second guess\ndepends_on = []\n');
  expect(readHeader(written).estimate).toBe(60);
  const mockup = '[mockup]\nurl = "https://a.example" # old\nnote = "kept"\nurl = "https://b.example" # new\n';
  const linked = withKey(mockup, "mockup", "url", "https://c.example");
  expect(linked).toBe('[mockup]\nnote = "kept"\nurl = "https://c.example" # new\n');
  expect(readHeader(linked)).toEqual({ mockup: { note: "kept", url: "https://c.example" } });
});

test("setting a key repeated in one evidence entry leaves it once there and the other entries as written", () => {
  const before = '[[evidence]]\nfile = "01.png"\nfile = "01b.png"\nstate = "before"\n\n';
  const after = '\n[[evidence]]\nfile = "03.png"\nstate = "after"\n';
  const source = `${before}[[evidence]]\nfile = "02.png" # old\nstate = "during"\nfile = "02b.png" # new\n${after}`;
  const written = withEntryKey(source, "evidence", 1, "file", "02c.png");
  expect(written).toBe(`${before}[[evidence]]\nstate = "during"\nfile = "02c.png" # new\n${after}`);
  expect(readHeader(written).evidence).toEqual([
    { file: "01b.png", state: "before" }, { file: "02c.png", state: "during" }, { file: "03.png", state: "after" },
  ]);
  expect(withEntryKey(source, "evidence", 1, "file", "02b.png")).toBe(source);
});

test("removing a repeated key drops every line of it", () => {
  const removed = withKey(REPEATED, "", "estimate", undefined);
  expect(removed).toBe('ui_change = "none"\n# after the spike\ndepends_on = []\n');
  expect(readHeader(removed).estimate).toBeUndefined();
});

test("setting a repeated key to the value already shown leaves the header as written, also when its last line cannot be read", () => {
  expect(withKey(REPEATED, "", "estimate", 40)).toBe(REPEATED);
  const unread = "estimate = 20\nestimate = 40 # shown\nestimate = 25.0\n";
  expect(readHeader(unread).estimate).toBe(40);
  expect(withKey(unread, "", "estimate", 40)).toBe(unread);
  expect(withKey(unread, "", "estimate", 60)).toBe("estimate = 60\n");
});

test("a key-like line inside a multi-line string is not a repeat of the key", () => {
  const source = '[mockup]\nurl = "https://a.example" # live\nnote = """\nit was \\"""\nurl = "https://old.example"\n""" # why\n';
  expect((readHeader(source).mockup as Table).url).toBe("https://a.example");
  expect(withKey(source, "mockup", "url", "https://b.example")).toBe(source.replace("a.example", "b.example"));
});

test("dropping a repeat whose unread value spans lines drops all of its lines", () => {
  const evidence = `[[evidence]]\nfile = "01.png"\nstate = """\nthe row\n# at dawn\n"""\nstate = "dusk" # now\n`;
  const written = withEntryKey(evidence, "evidence", 0, "state", "noon");
  expect(written).toBe('[[evidence]]\nfile = "01.png"\nstate = "noon" # now\n');
  const mixed = `depends_on = [\n  "HOLO-1", # ]\n  ['''\n]''', 3],\n]\ndepends_on = ["HOLO-2"]\n`;
  expect(withKey(mixed, "", "depends_on", ["HOLO-3"])).toBe('depends_on = ["HOLO-3"]\n');
});

test("quoted and bare spellings of a key are one key when it is set or removed", () => {
  for (const spelling of ['"estimate"', "'estimate'", String.raw`"\u0065stimate"`]) {
    const source = `${spelling} = 20\nui_change = "none"\nestimate = 40 # now\n`;
    expect(Bun.TOML.parse(withKey(source, "", "estimate", 60))).toEqual({ ui_change: "none", estimate: 60 });
    expect(Bun.TOML.parse(withKey(source, "", "estimate", undefined))).toEqual({ ui_change: "none" });
  }
  const other = '[mockup]\nurl = "https://a.example"\n\n["other"]\nurl = "https://b.example"\n';
  expect(withKey(other, "mockup", "url", "https://c.example")).toBe(other.replace("a.example", "c.example"));
});

test("a key held once in each of two tables of one name is not dropped from either", () => {
  const source = '[mockup]\nurl = "https://a.example" # one\n\n[mockup]\nurl = "https://b.example" # two\n';
  const written = withKey(source, "mockup", "url", "https://c.example");
  expect(written.match(/^url = .*$/gm)).toHaveLength(2);
  expect(written).toContain("# one\n");
  expect(written).toContain("# two\n");
});

/** `source` after the edit form's evidence rows are changed by `change` and saved. */
function savedEvidence(source: string, change: (rows: Evidence[]) => Evidence[]): string {
  const body = `+++\n${source}+++\n# Title\n`;
  const loaded = loadEdit(body, null);
  return composeEdit(body, loaded, { ...loaded, evidence: change(loaded.evidence) }).slice("+++\n".length, -"+++\n# Title\n".length);
}

test("editing one evidence row in the form leaves a repeated key of another row as written", () => {
  const source = '[[evidence]]\nfile = "01.png"\nstate = "" # fill in later\nstate = 2 # operator shorthand\n\n[[evidence]]\nfile = "02.png"\nstate = "dawn"\n';
  expect(savedEvidence(source, ([first, second]) => [first!, { ...second!, state: "dusk" }])).toBe(source.replace("dawn", "dusk"));
});

test("setting a multi-line array the reader cannot read writes it whole, so the new value reads back", () => {
  const source = 'depends_on = [\n  "HOLO-1",,\n  "HOLO-2",\n] # blockers\nestimate = 30\n';
  expect(readHeader(source)).toEqual({ estimate: 30 });
  const written = withKey(source, "", "depends_on", ["HOLO-1", "HOLO-2", "HOLO-9"]);
  expect(written).toBe('depends_on = ["HOLO-1", "HOLO-2", "HOLO-9"] # blockers\nestimate = 30\n');
  expect(readHeader(written)).toEqual({ depends_on: ["HOLO-1", "HOLO-2", "HOLO-9"], estimate: 30 });
});

test("setting a repeated key whose last value the reader cannot read writes on that last line and keeps its comment", () => {
  const source = 'estimate = 20 # first\nui_change = "none"\nestimate = 0x28 # last\n';
  expect(withKey(source, "", "estimate", 60)).toBe('ui_change = "none"\nestimate = 60 # last\n');
  const note = '[mockup]\nnote = "short" # first\nurl = "https://a.example"\nnote = """\nlong\n""" # last\n';
  expect(withKey(note, "mockup", "note", "new")).toBe('[mockup]\nurl = "https://a.example"\nnote = "new" # last\n');
  const evidence = '[[evidence]]\nstate = "dawn" # first\nfile = "01.png"\nstate = """\nlong\n""" # last\n';
  expect(withEntryKey(evidence, "evidence", 0, "state", "dusk")).toBe('[[evidence]]\nfile = "01.png"\nstate = "dusk" # last\n');
});

test("an edit in a header of mixed line endings keeps every other line's ending and the edited line's own", () => {
  const body = (estimates: string) => `+++\n${estimates}depends_on = [\r\n  "HOLO-1",\n]\r\n+++\n# Title\n`;
  const source = body("estimate = 20\r\n# after the spike\nestimate = 40\n");
  const loaded = loadEdit(source, null);
  expect(composeEdit(source, loaded, { ...loaded, estimate: "60" })).toBe(body("# after the spike\nestimate = 60\n"));
  expect(composeEdit(source, loaded, { ...loaded, dependsOn: ["HOLO-1", "HOLO-2"] })).toBe(
    source.replace('  "HOLO-1",\n', '  "HOLO-1",\n  "HOLO-2",\r\n'));
});

const FIRST = `[[evidence]]
file = "01-row.png" # the row
# seen at dawn
state = "first" # old
state = "dawn" # the light
`;
const SECOND = `[[evidence]]
file = "02-flow.webm" # the flow
state = "starting" # old
state = "opening" # slow
`;
const FIRST_EDITED = '[[evidence]]\nfile = "01-bed.png" # the row\n# seen at dawn\nstate = "dusk" # the light\n';
const SECOND_EDITED = '[[evidence]]\nfile = "01-door.webm" # the flow\nstate = "closing" # slow\n';

test("an evidence row whose file and state both change keeps its comments when a row like its old self is added", () => {
  const saved = savedEvidence(FIRST, ([first]) => [{ ...first!, file: "01-bed.png", state: "dusk" }, { file: "02-row.png", state: "dawn" }]);
  expect(saved).toBe(`${FIRST_EDITED}\n[[evidence]]\nfile = "02-row.png"\nstate = "dawn"\n`);
});

test("an edited evidence row keeps its comments when another row is removed, and when one is removed and one added", () => {
  const source = `${FIRST}\n${SECOND}`;
  const edited = (row: Evidence | undefined) => ({ ...row!, file: "01-door.webm", state: "closing" });
  expect(savedEvidence(source, ([, second]) => [edited(second)])).toBe(SECOND_EDITED);
  expect(savedEvidence(source, ([, second]) => [edited(second), { file: "02-new.png", state: "new" }])).toBe(
    `${SECOND_EDITED}\n[[evidence]]\nfile = "02-new.png"\nstate = "new"\n`);
});

test("an evidence row edited and moved takes its comments along, and the row it passes keeps its repeated key as written", () => {
  const saved = savedEvidence(`${FIRST}\n${SECOND}`, ([first, second]) => [{ ...second!, file: "01-door.webm", state: "closing" }, first!]);
  expect(saved).toBe(`${SECOND_EDITED}\n${FIRST}`);
});

test("a dotted key after an evidence entry's last plain key stays with that entry when entries are added or removed", () => {
  const first = '[[evidence]]\nfile = "01.png"\nsize.width = 800\n';
  const source = `${first}\n${SECOND}`;
  expect(withEntries(source, "evidence", [1])).toBe(SECOND);
  expect(withEntries(source, "evidence", [1, 0])).toBe(`${SECOND}\n${first}`);
});

test("a table whose quoted name holds a dot is not read or edited as a nested table", () => {
  const other = '[["mockup.boards"]]\nurl = "https://other.example"\n';
  const source = `[[mockup.boards]]\nurl = "https://a.example"\n\n${other}`;
  expect(readHeader(source)).toEqual({ mockup: { boards: [{ url: "https://a.example" }] }, "mockup.boards": [{ url: "https://other.example" }] });
  expect(withEntries(source, "mockup.boards", [])).toBe(other);
});
