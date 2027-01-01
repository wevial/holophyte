import { useContext, useEffect, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate, useParams } from "@tanstack/react-router";
import { useQueryClient } from "@tanstack/react-query";
import { editTicket } from "../../lib/boardWrites";
import { formatAge, formatClock } from "../../lib/format";
import { checkSummary, count } from "../checker";
import { Btn } from "../components/Btn";
import { BlastRadiusField, CheckerPanel, checkMarks, CriteriaField, DependsField, EstimateField, EvidenceField, Field, PriorityField, TICKET_INPUT, UiChangeField, useTicketCheck } from "../components/TicketFields";
import { PageHeader } from "../components/PageHeader";
import { useToast } from "../components/Toast";
import { FoldChevron } from "../components/icons";
import { useBoards, useReadiness } from "../queries";
import { PollDepsContext } from "../scope";
import { pickedBody, pickedSide, priorityPart, sectionParts, type Part, type Pick } from "../sectionPicks";
import { useTicketPage } from "../ticket";
import { changedNames, composeEdit, hasHeader, hasMockup, loadEdit, otherText, rawParts, removedOthers, same, shownEvidence, type EditFields } from "../ticketEdit";
import { clampEstimate } from "../ticketForm";
import { hostCards } from "../tickets";
import { NotFound } from "./Placeholder";
import { CRUMB_LINK, FORM_CARD, SAVE_CARD } from "./runShared";

const SETTLED = new Set(["merged", "abandoned"]);
const COLUMN_WORDS: Record<string, string> = { ready: "Ready", backlog: "Backlog" };

function monoNumbers(line: string): ReactNode {
  return line.split(/(\d\w*)/).map((part, index) => index % 2 ? <span key={index} className="font-mono text-[12.5px]">{part}</span> : part);
}

function Frame({ project, ticketKey, line, children }: { project: string; ticketKey: string; line?: string; children?: ReactNode }) {
  return (
    <div className="px-6 pb-8 pt-5 max-[720px]:px-4">
      <section aria-labelledby="page-title" className="mx-auto max-w-[1180px]">
        <nav aria-label="Breadcrumb" className="font-mono text-[12px] text-ink-3">
          <Link to="/tickets" search={{}} className={CRUMB_LINK}>Tickets</Link>{" / "}
          <Link to="/tickets" search={{ project }} className={CRUMB_LINK}>{project}</Link>{" / "}
          <Link to="/tickets/$project/$key" params={{ project, key: ticketKey }} search={{}} className={CRUMB_LINK}>{ticketKey}</Link>{" / edit"}
        </nav>
        <div className="mt-5"><PageHeader title={`Edit ${ticketKey}`} count={line == null ? undefined : { text: monoNumbers(line) }} /></div>
        {children}
      </section>
    </div>
  );
}

/** The revision the page loaded: its body and priority, and who saved it when. */
interface Loaded {
  revision: number;
  body: string;
  priority: number | null;
  at: number | null;
  author: string | null;
  column: string | null;
}

/** The note under Save: what it would change, or why it is held. */
function saveNote(changes: string[], errors: number, blocks: boolean, ticketKey: string): string {
  if (!changes.length) return "No changes yet.";
  if (errors && blocks) return `Fix ${count(errors, "error", "errors")} to save.`;
  if (errors) return `${count(errors, "error", "errors")} · it saves as a draft and stays in Backlog.`;
  return `${count(changes.length, "change", "changes")} · ${changes.join(", ")} · the next run of ${ticketKey} reads the new text`;
}

export function EditTicket() {
  const { project, key } = useParams({ from: "/tickets/$project/$key/edit" });
  const page = useTicketPage(project, key);
  const deps = useContext(PollDepsContext);
  const host = page.kind === "ticket" ? [page.host] : [];
  const board = useBoards(host, deps)[0]?.board;
  const readiness = useReadiness(host, deps);
  const handed = useLocation({ select: location => handedDraft(location.state) });
  if (page.kind === "unknown_project") return <NotFound />;
  if (page.kind === "not_mirrored") {
    return <Frame project={project} ticketKey={key}><p className="mt-6 font-sans text-[14px] text-ink-3">No host of {project} has mirrored {key}.</p></Frame>;
  }
  if (page.kind === "loading" || board == null) return <Frame project={project} ticketKey={key}><p className="mt-6 text-ink-3">Loading {key}…</p></Frame>;
  const { ticket } = page;
  const card = board.columns.flatMap((column) => column.tickets).find((each) => each.ticket === key);
  const revision = ticket.current?.revision ?? card?.revision ?? null;
  const settled = SETTLED.has(ticket.status);
  if (board.editable !== true || revision == null || settled) {
    return (
      <Frame project={project} ticketKey={key}>
        <div className="mt-6 font-sans text-[14px] text-ink-2">
          <p>{settled ? `${key} is ${ticket.status} and can no longer be edited.` : `${key} cannot be edited from the console: its board is on Linear, or its host has actions off.`}</p>
          <Link to="/tickets/$project/$key" params={{ project, key }} search={{}} className="mt-3 inline-block text-act underline">Back to {key}</Link>
        </div>
      </Frame>
    );
  }
  const loaded: Loaded = {
    revision,
    body: ticket.current?.body ?? ticket.body,
    priority: ticket.current ? ticket.current.priority : card?.priority ?? null,
    at: ticket.current?.at ?? null,
    author: ticket.current?.author ?? null,
    column: ticket.current?.column ?? card?.column ?? null,
  };
  const cards = hostCards(page.host, board, readiness, page.now);
  return <EditForm key={`${project}/${key}`} project={project} ticketKey={key} base={page.host.base} loaded={loaded} cards={cards} now={page.now} handed={handed} />;
}

/** A scout's draft handed to the page: its body, the scout, and the revision it revises. */
interface Handed {
  draft: string;
  scout: number;
  revision: number;
}

function handedDraft({ draft, scout, revision }: { draft?: string; scout?: number; revision?: number }): Handed | null {
  return draft == null || scout == null || revision == null ? null : { draft, scout, revision };
}

/** What the page read of revision `loaded`: its fields as the form draws them. */
const readOf = (loaded: Loaded) => ({ ...loaded, fields: loadEdit(loaded.body, loaded.priority), mockup: hasMockup(loaded.body), header: hasHeader(loaded.body), raw: rawParts(loaded.body) });
type Read = ReturnType<typeof readOf>;

function ConflictIcon() {
  return (
    <svg viewBox="0 0 16 16" width={16} height={16} fill="none" stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" className="mt-1 size-4 shrink-0 text-bad">
      <path d="M8 2 14.5 13.5h-13z" />
      <path d="M8 6.3v3.2M8 11.6v.1" />
    </svg>
  );
}

/** A part's text as its box shows it: without its heading line. */
const shown = (text: string | null) => (text === null ? "(removed)" : text.replace(/^## [^\n]*\n/, "").trim() || "(empty)");

/** The banner a newer revision raises over an edit: who saved it, each part
 *  both sides changed side by side with its pick, and the two ways out. */
function ConflictBanner({ ticketKey, started, newer, parts, picks, onPick, onLoad, onTake }: {
  ticketKey: string; started: number; newer: Loaded; parts: Part[]; picks: Record<string, Pick>;
  onPick: (key: string, pick: Pick) => void; onLoad: () => void; onTake: () => void;
}) {
  const theirChanges = parts.filter(part => part.theirs !== part.base).map(part => part.name);
  const clashes = parts.filter(part => part.side === "both");
  const unpicked = clashes.some(part => !Object.hasOwn(picks, part.key));
  const line = [
    `you started from revision ${started}`,
    `${newer.author ?? "someone"} saved revision ${newer.revision}${newer.at != null ? ` at ${formatClock(newer.at)}` : ""}`,
    theirChanges.length ? `it changed ${[...new Set(theirChanges)].join(", ")}` : "it changed no section",
    "nothing is saved yet",
  ].join(" · ");
  const box = (label: string, text: string | null) => (
    <div className="min-w-0 border border-rule bg-paper-2 p-3">
      <div className="font-mono text-[11px] font-medium uppercase tracking-[.08em] text-ink-2">{label}</div>
      <p className="mt-2 whitespace-pre-wrap text-[14px] text-ink [overflow-wrap:anywhere]">{shown(text)}</p>
    </div>
  );
  return (
    <div role="alert" aria-label="Newer revision" className="border border-rule bg-paper p-5 shadow-[inset_3px_0_0_var(--bad)]">
      <div className="flex items-start gap-3">
        <ConflictIcon />
        <div className="min-w-0">
          <p className="font-sans text-[16px] font-semibold text-ink">{ticketKey} changed while you were editing.</p>
          <p className="mt-1 font-mono text-[12.5px] text-ink-2 [overflow-wrap:anywhere]">{line}</p>
        </div>
      </div>
      {clashes.map(part => (
        <section key={part.key} aria-label={part.name} data-part={part.key} className="mt-5">
          <h2 className="text-[14px] font-semibold text-ink">{part.name}</h2>
          <div className="mt-2 grid gap-3 min-[720px]:grid-cols-2">
            {box(`REVISION ${newer.revision}, THEIRS`, part.theirs)}
            {box("YOURS", part.mine)}
          </div>
          <div className="mt-3 flex flex-wrap gap-2">
            <Btn aria-pressed={picks[part.key] === "mine"} onClick={() => onPick(part.key, "mine")}>Keep mine</Btn>
            <Btn aria-pressed={picks[part.key] === "theirs"} onClick={() => onPick(part.key, "theirs")}>Take theirs</Btn>
          </div>
        </section>
      ))}
      <div className="mt-5 flex flex-wrap gap-2">
        <Btn variant="primary" disabled={unpicked} onClick={onLoad}>Load revision {newer.revision} with these picks</Btn>
        <Btn onClick={onTake}>Take revision {newer.revision}, drop mine</Btn>
      </div>
      {unpicked && <p className="mt-3 font-mono text-[12px] text-ink-2">Pick a side for each section.</p>}
    </div>
  );
}

function EditForm({ project, ticketKey, base, loaded, cards, now, handed }: { project: string; ticketKey: string; base: string; loaded: Loaded; cards: ReturnType<typeof hostCards>; now: number; handed: Handed | null }) {
  const deps = useContext(PollDepsContext);
  const navigate = useNavigate();
  const toast = useToast();
  const client = useQueryClient();
  const [edit, setEdit] = useState<{ origin: Read; read: Read; handed: Handed | null }>(() => {
    const origin = readOf(loaded);
    return { origin, read: handed == null ? origin : readOf({ ...loaded, body: handed.draft }), handed };
  });
  const { origin, read } = edit;
  const tookDraft = handed != null;
  useEffect(() => {
    if (tookDraft) void navigate({ to: "/tickets/$project/$key/edit", params: { project, key: ticketKey }, search: {}, state: {}, replace: true });
  }, [tookDraft, navigate, project, ticketKey]);
  const drawn = (part: string) => !read.raw.has(part);
  const [fields, setFields] = useState<EditFields>(read.fields);
  const [picks, setPicks] = useState<Record<string, Pick>>({});
  const [dependency, setDependency] = useState("");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<string[]>([]);
  const body = composeEdit(read.body, read.fields, fields);
  const named = changedNames(origin.fields, fields);
  const removed = removedOthers(origin.fields, fields);
  const changes = named.length || body === origin.body ? named
    : sectionParts(origin.body, origin.body, body).filter(part => part.side === "mine").map(part => part.name);
  const newer = loaded.revision > origin.revision;
  const loadRevision = (next: Read, form: Read = next) => {
    setEdit({ origin: next, read: form, handed: null });
    setFields(form.fields);
    setPicks({});
    setRefusal([]);
  };
  if (newer && !changes.length) loadRevision(readOf(loaded));
  const parts = newer && changes.length ? [...sectionParts(origin.body, loaded.body, body), priorityPart(origin.priority, loaded.priority, fields.priority)] : null;
  const check = useTicketCheck(base, body, deps, ticketKey);
  const checked = checkMarks(check);
  const { judged, messagesOf, marks } = checked;
  const errors = judged?.problems.length ?? 0;
  const blocks = judged?.blocks === true;
  const set = <K extends keyof EditFields>(field: K, value: EditFields[K]) => setFields(previous => ({ ...previous, [field]: value }));
  const changed = (field: keyof EditFields) => !same(origin.fields[field], fields[field]);
  const estimate = clampEstimate(Number(fields.estimate) || 25);

  const input = (field: "title" | "summary" | "what" | "why" | "how" | "inScope" | "outOfScope" | "verify" | "notes", label: string, hint?: string, optional = false) => {
    const props = { id: `new-${label}`, value: fields[field], onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => set(field, event.target.value) };
    return <Field label={label} hint={hint} optional={optional} messages={messagesOf(label)} changed={changed(field)} extra={field === "verify" ? " · one a line, run as written" : undefined}>
      {field === "title" ? <input {...props} {...marks(label, `${TICKET_INPUT} font-sans`)} /> :
        <textarea {...props} rows={field === "summary" || field === "what" || field === "why" ? 2 : 3} {...marks(label, `${TICKET_INPUT} resize-y ${field === "verify" ? "font-mono" : "font-sans"}`)} />}
    </Field>;
  };
  const loadPicks = (parts: Part[]) => {
    const priority = pickedSide(parts.at(-1)!, picks) === "mine" ? fields.priority : loaded.priority;
    loadRevision(readOf(loaded), readOf({ ...loaded, body: pickedBody(loaded.body, body, parts, picks), priority }));
    toast(`Revision ${loaded.revision} loaded with your picks. Review, then save as revision ${loaded.revision + 1}.`);
  };
  const takeTheirs = () => {
    loadRevision(readOf(loaded));
    toast(`Took revision ${loaded.revision}. Your edits were dropped.`);
  };
  const discard = () => {
    loadRevision(origin);
    setDependency("");
  };
  const save = async () => {
    if (busy || !changes.length || blocks || parts) return;
    setBusy(true);
    setRefusal([]);
    const result = await editTicket(base, ticketKey, read.revision, body, deps.fetch, fields.priority);
    setBusy(false);
    if (!result.ok) {
      setRefusal("conflict" in result ? [`${ticketKey} changed since this page read it. Your edit is kept.`] : "problems" in result ? result.problems : [result.error]);
      if ("conflict" in result) void client.invalidateQueries({ queryKey: ["route", base] });
      return;
    }
    toast(`Saved ${ticketKey} as revision ${result.revision}.`);
    void client.invalidateQueries({ queryKey: ["fleet"] });
    void client.invalidateQueries({ queryKey: ["route", base] });
    void navigate({ to: "/tickets/$project/$key", params: { project, key: ticketKey }, search: {} });
  };
  const line = parts ? `revision ${origin.revision} · newer revision ${loaded.revision} exists`
    : edit.handed != null ? `revision ${origin.revision} + scout ${edit.handed.scout}'s draft${edit.handed.revision === origin.revision ? "" : ` of revision ${edit.handed.revision}`}`
    : read !== origin ? `revision ${origin.revision} + your picks`
    : [`revision ${read.revision}`, read.at != null && `saved ${formatAge(now - read.at)} ago${read.author ? ` by ${read.author}` : ""}`, read.column != null && COLUMN_WORDS[read.column]].filter(Boolean).join(" · ");

  return (
    <Frame project={project} ticketKey={ticketKey} line={line}>
      <div className="mt-6 grid min-w-0 items-start gap-6 min-[1100px]:grid-cols-[minmax(0,1fr)_300px]">
        <div className="min-w-0 space-y-6">
        {parts && <ConflictBanner ticketKey={ticketKey} started={origin.revision} newer={loaded} parts={parts} picks={picks}
          onPick={(key, pick) => setPicks(previous => ({ ...previous, [key]: pick }))} onLoad={() => loadPicks(parts)} onTake={takeTheirs} />}
        <div className={FORM_CARD}>
          <div>
            <p className="font-sans text-[13px] font-semibold text-ink">Project</p>
            <p data-project className="mt-1.5 font-sans text-[14px] text-ink [overflow-wrap:anywhere]">{project}</p>
          </div>
          {drawn("Title") && input("title", "Title", "The outcome, as the board card says it.")}
          {drawn("Summary") && input("summary", "Summary", "One or two sentences. Shown under the title on the card and in peek.")}
          {drawn("What / Why / How") && <div className="grid gap-5 min-[720px]:grid-cols-2">
            {input("what", "What")}{input("why", "Why", undefined, true)}
          </div>}
          {drawn("What / Why / How") && input("how", "How")}
          {drawn("In scope") && input("inScope", "In scope", "One a line.")}
          {drawn("Out of scope") && input("outOfScope", "Out of scope", "One a line.")}
          {drawn("Acceptance criteria") && <CriteriaField criteria={fields.criteria} marks={checked}
            onChange={(next, from) => setFields(previous => ({
              ...previous,
              criteria: next,
              criteriaFrom: from.map(index => index === null ? null : previous.criteriaFrom[index] ?? null),
              criteriaDetail: from.map(index => index === null ? "" : previous.criteriaDetail[index] ?? ""),
            }))}
            details={fields.criteriaDetail.map((detail, index) => {
              const from = fields.criteriaFrom[index];
              return detail || (from != null && read.fields.criteriaDetail[from]) ? detail : null;
            })}
            onDetail={(index, detail) => set("criteriaDetail", fields.criteriaDetail.map((each, at) => at === index ? detail : each))}
            changed={index => fields.criteriaFrom[index] !== index || fields.criteria[index] !== origin.fields.criteria[index]}
            detailChanged={index => {
              const from = fields.criteriaFrom[index];
              return fields.criteriaDetail[index] !== (from == null ? "" : origin.fields.criteriaDetail[from]);
            }} />}
          {drawn("Verify command(s)") && input("verify", "Verify commands", "The implementer runs these before review; a red one fails the run.")}
          <div className="flex flex-wrap gap-6">
            {drawn("Estimate & dependencies") && <EstimateField draft={fields.estimate} onDraft={draft => set("estimate", draft)} estimate={estimate} marks={checked} changed={changed("estimate")} />}
            <PriorityField priority={fields.priority} onChange={value => set("priority", value)} changed={changed("priority")} />
            {drawn("Estimate & dependencies") && <DependsField dependsOn={fields.dependsOn} onChange={next => set("dependsOn", next)} dependency={dependency} onDependency={setDependency} cards={cards} marks={checked} changed={changed("dependsOn")} />}
          </div>
          {(read.header || drawn("What / Why / How")) && <div className="space-y-5">
            <div className="grid gap-5 min-[720px]:grid-cols-2">
              <UiChangeField uiChange={fields.uiChange} onChange={value => set("uiChange", value)} marks={checked} changed={changed("uiChange")} />
              {read.header && <BlastRadiusField blastRadius={fields.blastRadius} onChange={value => set("blastRadius", value)} marks={checked} changed={changed("blastRadius")} />}
            </div>
            {(fields.uiChange === "major" || read.mockup) && drawn("Mock-up") && <>
              <Field label="Mock-up link" extra=" for a UI change" messages={messagesOf("Mock-up link")} changed={changed("mockupLink")}>
                <input id="new-Mock-up link" {...marks("Mock-up link", TICKET_INPUT)} placeholder="https://…" value={fields.mockupLink} onChange={event => set("mockupLink", event.target.value)} />
              </Field>
              {read.header ? <div className="grid gap-5 min-[720px]:grid-cols-[200px_minmax(0,1fr)]">
                <Field label="Approved on" messages={messagesOf("Approved on")} changed={changed("mockupApproved")}>
                  <input id="new-Approved on" type="date" {...marks("Approved on", `${TICKET_INPUT} font-mono`)} value={fields.mockupApproved} onChange={event => set("mockupApproved", event.target.value)} />
                </Field>
                <Field label="What was approved" messages={messagesOf("What was approved")} changed={changed("mockupNote")}>
                  <input id="new-What was approved" {...marks("What was approved", `${TICKET_INPUT} font-sans`)} value={fields.mockupNote} onChange={event => set("mockupNote", event.target.value)} />
                </Field>
              </div> : <Field label="Approval" changed={changed("mockupApproval")}>
                <input id="new-Approval" className={`${TICKET_INPUT} font-mono`} value={fields.mockupApproval} onChange={event => set("mockupApproval", event.target.value)} />
              </Field>}
              <Field label="Boards" optional hint="One image link a line." messages={messagesOf("Boards")} changed={changed("mockupImages")}>
                <textarea id="new-Boards" rows={3} {...marks("Boards", `${TICKET_INPUT} font-mono`)} value={fields.mockupImages} onChange={event => set("mockupImages", event.target.value)} />
              </Field>
            </>}
          </div>}
          {read.header && <EvidenceField evidence={fields.evidence} onChange={next => set("evidence", next)} marks={checked}
            changed={index => !same(shownEvidence(fields.evidence)[index], shownEvidence(origin.fields.evidence)[index])} />}
          {drawn("Implementation notes") && input("notes", "Implementation notes", "Files, helpers and constraints the implementer should know.", true)}
          {fields.others.length + removed.length > 0 && <div>
            <details open={read.raw.size > 0 || removed.length > 0} className="group">
              <summary className="flex h-[30px] min-w-0 cursor-pointer items-center gap-2.5 border-b border-hair font-sans text-[13px] font-semibold text-ink">
                <span className="flex group-open:[&>svg]:rotate-90"><FoldChevron open={false} /></span>
                <span className="shrink-0 whitespace-nowrap">Other sections</span><span className="min-w-0 truncate font-normal text-ink-3">{[...fields.others, ...removed].map(other => other.name).join(" · ")}</span>
              </summary>
              <div className="mt-4 space-y-5">
                {fields.others.map((other, at) => <Field key={other.index} label={other.name} optional changed={other.text !== otherText(fields, at, origin.fields)}>
                  <textarea id={`new-${other.name}`} rows={3} className={`${TICKET_INPUT} resize-y font-sans`} value={other.text}
                    onChange={event => set("others", fields.others.map((each, index) => index === at ? { ...each, text: event.target.value } : each))} />
                </Field>)}
                {removed.map(other => <Field key={other.index} label={other.name} optional changed extra=" · removed on save">
                  <p id={`new-${other.name}`} className="mt-2 whitespace-pre-wrap text-[14px] text-ink-3 line-through [overflow-wrap:anywhere]">{other.text}</p>
                </Field>)}
              </div>
            </details>
          </div>}
        </div>
        </div>
        <aside aria-label="Save revision" className="min-w-0">
          <CheckerPanel summary={checkSummary(check, true)} marks={checked} />
          <div className={SAVE_CARD}>
            <div className="flex flex-wrap gap-2">
              <Btn variant="primary" busy={busy} busyLabel="Saving…" disabled={!changes.length || blocks || parts != null} onClick={() => void save()}>Save revision {read.revision + 1}</Btn>
              <Btn disabled={busy || !changes.length} onClick={discard}>Discard</Btn>
            </div>
            <p className="mt-3 font-sans text-[13px] text-ink-2">{parts ? "Resolve the newer revision first. Your edit is safe." : saveNote(changes, errors, blocks, ticketKey)}</p>
            {refusal.length > 0 && !parts && <ul role="alert" className="mt-4 space-y-2 text-[13px] text-bad [overflow-wrap:anywhere]">{refusal.map((problem, index) => <li key={index}>{problem}</li>)}</ul>}
          </div>
        </aside>
      </div>
    </Frame>
  );
}
