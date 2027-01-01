/** A local date in a header, written bare: `approved = 2026-10-19`. */
export class HeaderDate {
  constructor(readonly iso: string) {}
}
type Scalar = string | number | HeaderDate;
export type Value = Scalar | string[] | Table | Table[];
export interface Table { [key: string]: Value }

const FENCE = "+++";
const KEY_ORDER: Record<string, string[]> = {
  "": ["ui_change", "blast_radius", "estimate", "depends_on", "orchestration", "implementer"],
  "mockup": ["url", "approved", "note"],
  "mockup.boards": ["url", "caption"],
  "evidence": ["file", "state"],
};
const TABLE_ORDER = ["mockup", "mockup.boards", "evidence"];

/** Where `text`'s header sits: `start` to `end` is its TOML, between the
 *  opening `+++` line and the end of the closing one at `close`.
 *  A header opens only before the H1 and must close. */
export function headerSpan(text: string): { start: number; end: number; close: number } | null {
  let start = -1;
  for (const line of text.matchAll(/[^\n]*(?:\n|$)/g)) {
    if (!line[0]) break;
    const content = line[0].replace(/\r?\n$/, "");
    if (start < 0) {
      if (/^#(?:\s|$)/.test(content)) return null;
      if (content === FENCE) start = line.index + line[0].length;
    } else if (content === FENCE) return { start, end: line.index, close: line.index + line[0].length };
  }
  return null;
}

/** `names` is the item's table, name by name, and `path` the same as TOML writes it. */
interface Item { kind: "key" | "table" | "array"; names: string[]; path: string; key: string; value?: Scalar | string[]; first: number; last: number; comment?: string }

class Cursor {
  at = 0;
  constructor(readonly text: string) {}
  get rest() { return this.text.slice(this.at); }
  line() { return this.text.slice(0, this.at).split("\n").length - 1; }
  take(pattern: RegExp): RegExpExecArray | null {
    const found = new RegExp(pattern.source, "y");
    found.lastIndex = this.at;
    const match = found.exec(this.text);
    if (match) this.at += match[0].length;
    return match;
  }
  /** Spaces, and with `lines` newlines and comments too. */
  skip(lines = false) {
    this.take(lines ? /(?:[ \t\r\n]|#[^\n]*)*/ : /[ \t]*/);
  }
  fail(what: string): never {
    throw new Error(`header line ${this.line() + 1}: ${what}`);
  }
}

const ESCAPES: Record<string, string> = { b: "\b", t: "\t", n: "\n", f: "\f", r: "\r", '"': '"', "\\": "\\" };

function basicString(cursor: Cursor): string {
  const match = cursor.take(/"((?:[^"\\\n]|\\.)*)"/) ?? cursor.fail("an unclosed string");
  return match[1]!.replace(/\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.)/g, (escape, code: string) => {
    if (code.length > 1) return String.fromCodePoint(parseInt(code.slice(1), 16));
    return ESCAPES[code] ?? cursor.fail(`an unknown escape ${escape}`);
  });
}

function scalar(cursor: Cursor): Scalar {
  if (cursor.rest.startsWith('"""') || cursor.rest.startsWith("'''")) cursor.fail("a multi-line string");
  if (cursor.rest.startsWith('"')) return basicString(cursor);
  const literal = cursor.take(/'([^'\n]*)'/);
  if (literal) return literal[1]!;
  const date = cursor.take(/\d{4}-\d{2}-\d{2}(?![\dT:])/);
  if (date) return new HeaderDate(date[0]);
  const number = cursor.take(/[+-]?\d+(?:_\d+)*(?![\w.:-])/);
  if (number) return Number(number[0].replace(/_/g, ""));
  return cursor.fail("a value outside strings, whole numbers, dates and string arrays");
}

/** A bare or quoted key by the name it spells, or null. */
function keyName(cursor: Cursor): string | null {
  if (cursor.rest.startsWith('"')) return basicString(cursor);
  return cursor.take(/[A-Za-z0-9_-]+/)?.[0] ?? cursor.take(/'([^'\n]*)'/)?.[1] ?? null;
}

function value(cursor: Cursor): Scalar | string[] {
  if (!cursor.take(/\[/)) return scalar(cursor);
  const items: string[] = [];
  for (;;) {
    cursor.skip(true);
    if (cursor.take(/\]/)) return items;
    const item = scalar(cursor);
    if (typeof item !== "string") cursor.fail("an array holding other than strings");
    items.push(item);
    cursor.skip(true);
    if (cursor.take(/\]/)) return items;
    if (!cursor.take(/,/)) cursor.fail("an array item without a comma");
  }
}

function trailingComment(line: string): string | undefined {
  let quote = "";
  for (let at = 0; at < line.length; at += 1) {
    const char = line[at]!;
    if (quote === '"' && char === "\\") at += 1;
    else if (quote) quote = char === quote ? "" : quote;
    else if (char === '"' || char === "'") quote = char;
    else if (char === "#") return line.slice(at).replace(/\r$/, "");
  }
  return undefined;
}

/** Moves to the comment or line end after a statement the reader cannot
 *  read, past the strings and brackets in it that span lines; false when
 *  one of them never closes. */
function skipUnread(cursor: Cursor): boolean {
  let depth = 0;
  while (cursor.rest) {
    if (!depth && /^[#\n]/.test(cursor.rest)) return true;
    if (cursor.take(/[[{]/)) depth += 1;
    else if (cursor.take(/[\]}]/)) depth = Math.max(0, depth - 1);
    else if (!cursor.take(/"""(?:[^\\]|\\[^])*?"{3,5}|'''[^]*?'{3,5}|"(?!"")(?:[^"\\\n]|\\.)*"|'(?!'')[^'\n]*'|#[^\n]*|\n|[^[\]{}"'#\n]+/)) return false;
  }
  return !depth;
}

/** Each statement of `source` with the lines it spans; one it cannot read
 *  is left out, so it keeps the rest readable, but a key whose value it
 *  cannot read keeps its lines, with no value. */
function scan(source: string): Item[] {
  const items: Item[] = [];
  const cursor = new Cursor(source);
  let names: string[] = [];
  let path = "";
  while (cursor.at < source.length) {
    cursor.skip(true);
    if (cursor.at >= source.length) break;
    const first = cursor.line();
    const statement = cursor.at;
    let start = -1;
    let read: Scalar | string[] | undefined;
    try {
      const open = cursor.take(/\[\[?/);
      if (open) {
        const opened: string[] = [];
        do {
          cursor.skip();
          opened.push(keyName(cursor) ?? cursor.fail("a table header without a name"));
          cursor.skip();
        } while (cursor.take(/\./));
        if (cursor.take(/\]\]?/)?.[0].length !== open[0].length) cursor.fail("a table header with unmatched brackets");
        names = opened;
        path = names.map(name => /^[A-Za-z0-9_-]+$/.test(name) ? name : quoted(name)).join(".");
        items.push({ kind: open[0] === "[[" ? "array" : "table", names, path, key: "", first, last: first });
      } else {
        const key = keyName(cursor);
        if (key === null || !cursor.take(/[ \t]*=[ \t]*/)) return cursor.fail("a line that is not a key, a table or a comment");
        const item: Item = { kind: "key", names, path, key, first, last: first };
        items.push(item);
        start = cursor.at;
        read = value(cursor);
        item.last = cursor.line();
      }
      cursor.skip();
      const end = cursor.take(/(#[^\r\n]*)?\r?(?:\n|$)/) ?? cursor.fail("text after a value");
      if (end[1] && items.at(-1)!.kind === "key") items.at(-1)!.comment = end[1];
      if (read !== undefined) items.at(-1)!.value = read;
    } catch {
      const item = start >= 0 ? items.at(-1)! : null;
      const from = cursor.at = item ? start : statement;
      if (skipUnread(cursor)) {
        if (item) item.last = cursor.line();
        const comment = cursor.take(/#[^\r\n]*/);
        if (item) item.comment = comment?.[0];
      } else {
        cursor.at = from;
        if (item) item.comment = trailingComment(source.slice(from).split("\n", 1)[0]!);
      }
      cursor.take(/[^\n]*\n?/);
    }
  }
  return items;
}

/** A table with no prototype, so a key like `__proto__` is only its own. */
const empty = (): Table => Object.create(null) as Table;

function table(root: Table, names: string[]): Table {
  let at = root;
  for (const name of names) {
    const next = Object.hasOwn(at, name) ? at[name] : undefined;
    if (Array.isArray(next) && next.length && typeof next[0] === "object") at = next[next.length - 1] as Table;
    else if (next && typeof next === "object" && !Array.isArray(next) && !(next instanceof HeaderDate)) at = next;
    else at = at[name] = empty();
  }
  return at;
}

/** The keys, tables and table arrays of the header TOML `source`. */
export function readHeader(source: string): Table {
  const root = empty();
  for (const item of scan(source)) {
    if (item.kind === "table") table(root, item.names);
    else if (item.kind === "array") {
      const parent = table(root, item.names.slice(0, -1));
      const name = item.names.at(-1)!;
      const entries = Object.hasOwn(parent, name) && Array.isArray(parent[name]) ? parent[name] as Table[] : (parent[name] = []);
      entries.push(empty());
    } else if (item.value !== undefined) table(root, item.names)[item.key] = item.value;
  }
  return root;
}

const quoted = (text: string) => '"' + text.replace(/[\\"\u0000-\u001f\u007f]/g, char =>
  ({ "\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r" })[char] ??
  `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`) + '"';

function formatValue(value: Scalar | string[]): string {
  if (Array.isArray(value)) return `[${value.map(quoted).join(", ")}]`;
  if (value instanceof HeaderDate) return value.iso;
  return typeof value === "number" ? String(value) : quoted(value);
}

/** The rows of `source`, each with the line ending it was written with. */
const split = (source: string) => ({ eol: source.includes("\r\n") ? "\r\n" : "\n", rows: source.match(/[^\n]*\n|[^\n]+$/g) ?? [] as string[] });
const ended = (row: string, eol: string) => row.endsWith("\n") ? row : row + eol;
const join = (rows: string[], eol: string) => rows.map(row => ended(row, eol)).join("");
const blank = (row: string | undefined) => row === undefined || !row.trim();
const rank = (order: string[], name: string) => order.includes(name) ? order.indexOf(name) : order.length;

/** The rows from each table header to the next, the top level first. */
function segments(items: Item[], count: number) {
  const heads = items.filter(item => item.kind !== "key");
  const starts = [0, ...heads.map(head => head.first)];
  return starts.map((start, index) => ({ head: index ? heads[index - 1]! : null, start, end: starts[index + 1] ?? count }));
}

const keysIn = (items: Item[], { start, end }: { start: number; end: number }) =>
  items.filter(item => item.kind === "key" && item.first >= start && item.first < end);

/** Where a new table `path` goes: before the first table that sorts after it. */
function tableSlot(items: Item[], count: number, path: string): number {
  const later = items.find(item => item.kind !== "key" && rank(TABLE_ORDER, item.path) > rank(TABLE_ORDER, path));
  return later?.first ?? count;
}

function insertTable(rows: string[], at: number, lines: string[]) {
  const added = [...(at > 0 && !blank(rows[at - 1]) ? [""] : []), ...lines, ...(at < rows.length ? [""] : [])];
  rows.splice(at, 0, ...added);
}

interface ArrayItem { value: string; end: number; row: number; comma?: { row: number; at: number } }
interface ArrayRow { items: ArrayItem[]; comment?: string }

/** Each row of the multi-line array value written in `span`, or null when
 *  it holds other than strings and comments. */
function arrayRows(span: string[]): ArrayRow[] | null {
  const cursor = new Cursor(span.join(""));
  const starts = span.map((_, index) => span.slice(0, index).reduce((sum, row) => sum + row.length, 0));
  const rows: ArrayRow[] = span.map(() => ({ items: [] }));
  let last: ArrayItem | undefined;
  try {
    cursor.skip();
    if (keyName(cursor) === null || !cursor.take(/[ \t]*=[ \t]*\[/)) return null;
    for (;;) {
      cursor.skip();
      const at = cursor.line();
      const comment = cursor.take(/#[^\n]*/);
      if (comment) rows[at]!.comment = comment[0].replace(/\r$/, "");
      else if (cursor.take(/\]/)) return rows;
      else if (cursor.take(/,/) && last) last.comma = { row: at, at: cursor.at - 1 - starts[at]! };
      else if (!cursor.take(/\r?\n/)) {
        const item = scalar(cursor);
        if (typeof item !== "string") return null;
        rows[at]!.items.push(last = { value: item, end: cursor.at - starts[at]!, row: at });
      }
    }
  } catch {
    return null;
  }
}

/** The lines of the multi-line array `span` set to `value`: comment rows and
 *  rows whose items all stay are kept as written, other kept items and new
 *  ones are written one a row, and an item's trailing comment and comma go
 *  with it. Null when the kept items are reordered or the array is unread. */
function arrayLines(span: string[], key: string, value: string[], comment?: string): string[] | null {
  const rows = arrayRows(span);
  if (!rows) return null;
  const added = [...value];
  const keep = rows.map(row => row.items.map(item => {
    const at = added.indexOf(item.value);
    return at >= 0 && added.splice(at, 1).length > 0;
  }));
  const kept = rows.flatMap((row, r) => row.items.filter((_, i) => keep[r]![i]).map(item => item.value));
  if (JSON.stringify([...kept, ...added]) !== JSON.stringify(value)) return null;
  const indent = span.slice(1, -1).find(row => /^\s*["']/.test(row))?.match(/^\s*/)![0] ?? "  ";
  const head = rows[0]!;
  const last = rows.length - 1;
  const asWritten = (r: number) => keep[r]!.every(Boolean) && !(r === last && rows[r]!.items.length);
  const items = rows.flatMap(row => row.items);
  const closeGains = added.length > 0 || keep[last]!.some(Boolean);
  const commaKept = (comma: { row: number }) => asWritten(comma.row) && !(comma.row === last && closeGains);
  const strayCommas = (r: number) => items.filter(item => item.comma?.row === r && !(asWritten(item.row) && commaKept(item.comma))).map(item => item.comma!.at);
  const unseparated = (r: number) => {
    const text = strayCommas(r).sort((a, b) => b - a).reduce((row, at) => row.slice(0, at) + row.slice(at + 1), span[r]!);
    return text.trim() || !span[r]!.trim() ? text : null;
  };
  const lines: string[] = [];
  let open: { line: number; end: number } | null = null;
  const pushValues = (values: string[]) => {
    if (open && values.length) lines[open.line] = `${lines[open.line]!.slice(0, open.end)},${lines[open.line]!.slice(open.end)}`;
    if (values.length) open = null;
    lines.push(...values);
  };
  rows.slice(0, -1).forEach((row, r) => {
    if (asWritten(r)) {
      const text = unseparated(r);
      if (text === null) return;
      if (row.items.length) pushValues([text]);
      else lines.push(text);
      const item = row.items.at(-1);
      const end = item ? item.end - strayCommas(r).filter(at => at < item.end).length : 0;
      if (item) open = item.comma && commaKept(item.comma) ? null : { line: lines.length - 1, end };
      return;
    }
    if (!r) lines.push(`${span[0]!.match(/^\s*/)![0]}${key} = [${head.comment ? ` ${head.comment}` : ""}`);
    const values = row.items.filter((_, i) => keep[r]![i]).map(item => `${indent}${quoted(item.value)},`);
    if (values.length && r > 0 && row.comment) values[values.length - 1] += ` ${row.comment}`;
    pushValues(values);
  });
  const close = rows.at(-1)!;
  pushValues(close.items.filter((_, i) => keep[last]![i]).map(item => `${indent}${quoted(item.value)},`));
  pushValues(added.map(item => `${indent}${quoted(item)},`));
  lines.push(close.items.length ? `${span.at(-1)!.match(/^\s*/)![0]}]${comment ? ` ${comment}` : ""}` : unseparated(last)!);
  return lines;
}

/** The value `readHeader` gives a key with these `written` items. */
const shownValue = (written: Item[]) => written.findLast(item => item.value !== undefined)?.value;

/** Puts `lines` where the last of a key's `written` items stands and drops the others. */
function replaceKey(rows: string[], written: Item[], eol: string, lines: string[]) {
  const last = written.at(-1)!;
  const end = /\r?\n$/.exec(rows[last.last]!)?.[0] ?? eol;
  for (const item of written.slice().reverse()) rows.splice(item.first, item.last - item.first + 1, ...(item === last ? lines.map(line => ended(line, end)) : []));
}

/** `source` with `key` of table `path`, "" for the top level, set to
 *  `value`, or removed when it is undefined; a key already holding `value`
 *  keeps its lines as written, a key repeated in one table is left once,
 *  where its last value stands, and every other line stays. */
export function withKey(source: string, path: string, key: string, value: Scalar | string[] | undefined): string {
  const { eol, rows } = split(source);
  const items = scan(source);
  const written = segments(items, rows.length).map(segment => keysIn(items, segment).filter(item => item.path === path && item.key === key))
    .find(each => each.length) ?? [];
  const found = written.at(-1);
  const shown = shownValue(written);
  if (value !== undefined && JSON.stringify(shown) === JSON.stringify(value) && (shown instanceof HeaderDate) === (value instanceof HeaderDate)) return source;
  const line = `${key} = ${value === undefined ? "" : formatValue(value)}`;
  if (found) {
    const kept = Array.isArray(value) && Array.isArray(found.value) && found.last > found.first ? arrayLines(rows.slice(found.first, found.last + 1), key, value, found.comment) : null;
    replaceKey(rows, written, eol, kept ?? (value === undefined ? [] : [found.comment ? `${line} ${found.comment}` : line]));
    return join(rows, eol);
  }
  if (value === undefined) return source;
  const segment = segments(items, rows.length).find(each => (each.head?.kind === "table" && each.head.path === path) || (!each.head && !path));
  if (!segment) {
    insertTable(rows, tableSlot(items, rows.length, path), [`[${path}]`, line]);
    return join(rows, eol);
  }
  const order = KEY_ORDER[path] ?? [];
  const keys = keysIn(items, segment);
  const before = keys.filter(item => rank(order, item.key) < rank(order, key)).at(-1);
  const after = keys.find(item => rank(order, item.key) > rank(order, key));
  let at = before ? before.last + 1 : after ? after.first : segment.end;
  if (!before && !after) while (at > segment.start + (segment.head ? 1 : 0) && blank(rows[at - 1])) at -= 1;
  rows.splice(at, 0, line);
  return join(rows, eol);
}

/** `source` with its `[[path]]` entries replaced by `entries`: a number
 *  keeps that old entry's lines as written, comments and all, and a table
 *  is written fresh, its keys in their header order. Comment lines after an
 *  old entry's keys go with the entry after it, or after the last one. */
export function withEntries(source: string, path: string, entries: (Table | number)[]): string {
  const { eol, rows } = split(source);
  const items = scan(source);
  const old = segments(items, rows.length).filter(each => each.head?.kind === "array" && each.head.path === path);
  const ends = old.map(({ start, end }) => 1 + Math.max(...keysIn(items, { start, end }).map(item => item.last),
    start + rows.slice(start, end).findLastIndex(row => !blank(row) && !/^\s*#/.test(row))));
  const blocks = old.map((segment, index) => [
    ...(index ? rows.slice(ends[index - 1], old[index - 1]!.end).filter(row => !blank(row)) : []),
    ...rows.slice(segment.start, ends[index]),
  ]);
  const trailing = old.length ? rows.slice(ends.at(-1), old.at(-1)!.end) : [];
  const tail = trailing.some(row => !blank(row)) ? trailing : [];
  let at = old[0]?.start ?? tableSlot(items, rows.length, path);
  for (const segment of old.slice().reverse()) {
    rows.splice(segment.start, segment.end - segment.start);
    if (segment.start < at) at -= segment.end - segment.start;
  }
  while (at === rows.length && at > 0 && blank(rows[at - 1])) rows.splice(--at, 1);
  const order = KEY_ORDER[path] ?? [];
  const lines = entries.flatMap((entry, index) => {
    const separator = index ? [""] : [];
    if (typeof entry === "number") return [...separator, ...blocks[entry]!];
    const keys = Object.keys(entry).sort((a, b) => rank(order, a) - rank(order, b));
    return [...separator, `[[${path}]]`, ...keys.map(key => `${key} = ${formatValue(entry[key] as Scalar)}`)];
  });
  if (!tail.length) {
    if (lines.length) insertTable(rows, at, lines);
  } else rows.splice(at, 0, ...(lines.length && at > 0 && !blank(rows[at - 1]) ? [""] : []), ...lines, ...tail);
  return join(rows, eol);
}

/** `source` with `key` of its `index`th `[[path]]` entry set to `value`:
 *  the key's line rewritten in place, its comment kept and its repeats
 *  dropped, or a new line after the entry's keys that sort before it. */
export function withEntryKey(source: string, path: string, index: number, key: string, value: Scalar): string {
  const { eol, rows } = split(source);
  const items = scan(source);
  const segment = segments(items, rows.length).filter(each => each.head?.kind === "array" && each.head.path === path)[index];
  if (!segment) return source;
  const keys = keysIn(items, segment);
  const written = keys.filter(item => item.key === key);
  const found = written.at(-1);
  if (JSON.stringify(shownValue(written)) === JSON.stringify(value)) return source;
  const line = `${key} = ${formatValue(value)}`;
  if (found) replaceKey(rows, written, eol, [found.comment ? `${line} ${found.comment}` : line]);
  else {
    const order = KEY_ORDER[path] ?? [];
    const before = keys.filter(item => rank(order, item.key) < rank(order, key)).at(-1);
    rows.splice(before ? before.last + 1 : segment.start + 1, 0, line);
  }
  return join(rows, eol);
}
