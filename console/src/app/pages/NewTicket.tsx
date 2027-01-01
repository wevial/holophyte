import { useContext, useEffect, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "@tanstack/react-router";
import { useQueryClient } from "@tanstack/react-query";
import { z } from "zod";
import { fileTicket } from "../../lib/boardWrites";
import { formatClock } from "../../lib/format";
import { projectName } from "../../lib/derive";
import { checkSummary, fileNote } from "../checker";
import { Btn } from "../components/Btn";
import { BlastRadiusField, CheckerPanel, checkMarks, CriteriaField, DependsField, EstimateField, EvidenceField, Field, PriorityField, SMALL, TICKET_INPUT, UiChangeField, useTicketCheck } from "../components/TicketFields";
import { PageHeader } from "../components/PageHeader";
import { Picker } from "../components/Picker";
import { useToast } from "../components/Toast";
import { switcherRows } from "../projects";
import { useBoards, useReadiness } from "../queries";
import { PollDepsContext, useConsolePeers } from "../scope";
import { blankForm, clampEstimate, composeBody, fenceAfter, fieldOf, labelText, parseBody, withField, type Evidence } from "../ticketForm";
import { hostCards } from "../tickets";
import { CRUMB_LINK, FORM_CARD, GHOST, SAVE_CARD } from "./runShared";

const FIELDS = ["title", "summary", "what", "why", "how", "inScope", "outOfScope", "verify", "notes"] as const;
type TextField = typeof FIELDS[number];

/** Whether a date input can hold `value`: empty, or a calendar day from year 1
 *  to the last one a `Date` reaches, its year in four digits or more. */
function isDateInput(value: string) {
  const [, year, month, day] = /^(\d{4,6})-(\d{2})-(\d{2})$/.exec(value) ?? [];
  if (!year) return value === "";
  return Number(year) > 0 && new Date(`+${year.padStart(6, "0")}-${month}-${day}T00:00:00Z`).getUTCDate() === Number(day);
}

const enteredSchema = z.object({
  values: z.record(z.enum(FIELDS), z.string()),
  criteria: z.array(z.string()).min(1),
  estimate: z.string().regex(/^(?:-?\d*\.?\d+(?:[eE][-+]?\d+)?)?$/).refine(draft => Number.isFinite(Number(draft))),
  dependsOn: z.array(z.string()),
  dependency: z.string(),
  uiChange: z.string().nullable(),
  blastRadius: z.string().nullable(),
  mockupLink: z.string(),
  mockupBoards: z.string(),
  approved: z.string().refine(isDateInput),
  approvedEntered: z.boolean(),
  approvedNote: z.string(),
  evidence: z.array(z.object({ file: z.string(), state: z.string() })),
});
type Entered = z.infer<typeof enteredSchema>;

const emptyValues = () => Object.fromEntries(FIELDS.map(field => [field, ""])) as Record<TextField, string>;
const draftKey = (project: string) => `holo.newTicket.${project}`;
const today = () => new Date().toISOString().slice(0, 10);

function newForm() {
  const form = blankForm();
  form.sections = form.sections.filter(section => section.name !== "Acceptance criteria" && section.name !== "Estimate & dependencies");
  return withField(form, "estimate", 25);
}

function readDraft(project: string) {
  try {
    const draft = JSON.parse(localStorage.getItem(draftKey(project)) ?? "null");
    if (!draft || typeof draft.body !== "string" || typeof draft.savedAt !== "number" ||
      !Number.isFinite(new Date(draft.savedAt).getTime()) ||
      !(draft.priority === null || (Number.isInteger(draft.priority) && draft.priority >= 0 && draft.priority <= 4))) return null;
    const entered = enteredSchema.safeParse(draft.entered);
    return { entered: entered.success ? entered.data : enteredIn(draft.body), priority: draft.priority as number | null, savedAt: draft.savedAt as number | null };
  } catch {
    return null;
  }
}

function enteredIn(body: string): Entered {
  const form = parseBody(body);
  const values = emptyValues();
  for (const field of FIELDS) {
    const value = fieldOf(form, field);
    values[field] = Array.isArray(value) ? value.join("\n") : field === "notes" ? value.replace(/^- /gm, "") : value;
  }
  const proseStart = form.sections.findIndex(section => section.name === "What / Why / How");
  const proseEnd = form.sections.map(section => section.name).lastIndexOf("In scope");
  const proseSections = proseStart < 0 ? [] : form.sections.slice(proseStart, proseEnd < 0 ? undefined : proseEnd);
  const prose = proseSections.map((section, index) => (index ? section.heading : "") + section.text).join("");
  restoreProse(prose, values);
  const criteria = fieldOf(form, "criteria");
  const approval = /^Approved (\d{4}-\d{2}-\d{2}):[ \t]*(.*)$/.exec(fieldOf(form, "mockupApproval"));
  const approved = fieldOf(form, "mockupApproved") || approval?.[1];
  return {
    values,
    criteria: criteria.length ? criteria : [""],
    estimate: String(fieldOf(form, "estimate") ?? 25),
    dependsOn: fieldOf(form, "dependsOn"),
    dependency: "",
    uiChange: fieldOf(form, "uiChange"),
    blastRadius: fieldOf(form, "blastRadius"),
    mockupLink: fieldOf(form, "mockupLink"),
    mockupBoards: fieldOf(form, "mockupImages").map(image => image.replace(/^!\[[^\]]*\]\((.*)\)$/, "$1")).join("\n"),
    approved: approved || today(),
    approvedEntered: !!approved,
    approvedNote: fieldOf(form, "mockupNote") || approval?.[2] || "",
    evidence: fieldOf(form, "evidence"),
  };
}

function handedDraft(body: string) {
  try {
    return { entered: enteredIn(body), priority: 2, savedAt: null };
  } catch {
    return null;
  }
}

function restoreProse(prose: string, values: Record<TextField, string>) {
  let fence = "";
  let field: "what" | "why" | "how" | null = null;
  let start = 0;
  const finish = (end: number) => {
    if (field) values[field] = prose.slice(start, end).trimEnd();
  };
  for (const line of prose.matchAll(/[^\n]+|\n/g)) {
    const label = fence ? null : /^\*\*(What|Why|How|UI change|Blast radius):\*\*[ \t]*/.exec(line[0]);
    fence = fenceAfter(fence, prose, line.index);
    if (!label) continue;
    finish(line.index);
    field = label[1] === "What" ? "what" : label[1] === "Why" ? "why" : label[1] === "How" ? "how" : null;
    start = labelText(prose, line.index + label[0].length);
  }
  finish(prose.length);
}

function clearDraft(project: string) {
  try {
    localStorage.removeItem(draftKey(project));
  } catch {
    return;
  }
}

export function NewTicket() {
  const { project } = useParams({ from: "/tickets/$project/new" });
  const peers = useConsolePeers();
  const deps = useContext(PollDepsContext);
  const boards = useBoards(peers.hosts, deps);
  const editable = switcherRows(peers.hosts, peers.now, new Map()).flatMap(row => {
    const match = boards.find(({ host, board }) => board.editable && host.project != null && projectName(host.project) === row.name);
    return match && row.name != null ? [{ name: row.name, base: match.host.base }] : [];
  });
  const target = editable.find(row => row.name === project);
  const readiness = useReadiness(peers.hosts.filter(host => host.base === target?.base), deps);
  const answered = boards.some(({ host }) => host.project != null && projectName(host.project) === project);
  const [template, setTemplate] = useState(newForm);
  const [priority, setPriority] = useState<number | null>(2);
  const [dependency, setDependency] = useState("");
  const [mockupLink, setMockupLink] = useState("");
  const [mockupBoards, setMockupBoards] = useState("");
  const [approved, setApproved] = useState(today);
  const [approvedEntered, setApprovedEntered] = useState(false);
  const [approvedNote, setApprovedNote] = useState("");
  const [evidence, setEvidence] = useState<Evidence[]>([]);
  const [criteria, setCriteria] = useState([""]);
  const [estimateDraft, setEstimateDraft] = useState("25");
  const [estimateTyped, setEstimateTyped] = useState<string | null>(null);
  const estimate = clampEstimate(Number(estimateDraft) || 25);
  const dependsOn = fieldOf(template, "dependsOn");
  const uiChange = fieldOf(template, "uiChange");
  const blastRadius = fieldOf(template, "blastRadius");
  const cards = boards.filter(({ host }) => host.base === target?.base).flatMap(({ host, board }) => hostCards(host, board, readiness, peers.now));
  const [values, setValues] = useState(emptyValues);
  const [restoredAt, setRestoredAt] = useState<number | null>(null);
  const restore = (draft: ReturnType<typeof readDraft>) => {
    const entered = draft?.entered ?? enteredIn("");
    setTemplate(withField(withField(withField(newForm(), "dependsOn", entered.dependsOn), "uiChange", entered.uiChange), "blastRadius", entered.blastRadius));
    setValues(entered.values);
    setPriority(draft ? draft.priority : 2);
    setRestoredAt(draft?.savedAt ?? null);
    setDependency(entered.dependency);
    setCriteria(entered.criteria);
    setEstimateDraft(entered.estimate);
    setEstimateTyped(entered.estimate);
    setMockupLink(entered.mockupLink);
    setMockupBoards(entered.mockupBoards);
    setApproved(entered.uiChange === "major" || entered.approvedEntered ? entered.approved : today());
    setApprovedEntered(entered.approvedEntered);
    setApprovedNote(entered.approvedNote);
    setEvidence(entered.evidence);
  };
  const handed = useLocation({ select: location => location.state.draft });
  const [storedApart, setStoredApart] = useState(false);
  useEffect(() => {
    restore(handed == null ? readDraft(project) : handedDraft(handed));
    setStoredApart(handed != null);
  }, [project, handed]);
  const [busy, setBusy] = useState(false);
  const [problems, setProblems] = useState<string[]>([]);
  const navigate = useNavigate();
  const toast = useToast();
  const client = useQueryClient();
  let form = withField(withField(withField(template, "criteria", criteria), "estimate", estimate), "evidence", evidence);
  for (const field of FIELDS) {
    if (field === "inScope" || field === "outOfScope" || field === "verify") form = withField(form, field, values[field] ? values[field].split("\n") : []);
    else if (field === "notes") form = withField(form, field, values[field].split("\n").filter(line => line.trim()).map(line => `- ${line}`).join("\n"));
    else form = withField(form, field, values[field]);
  }
  if (uiChange === "major") {
    form = withField(withField(withField(form, "mockupLink", mockupLink), "mockupApproved", approved), "mockupNote", approvedNote);
    form = withField(form, "mockupImages", mockupBoards.split("\n").filter(url => url.trim()).map(url => `![board](${url.trim()})`));
  }
  const body = composeBody(form);
  const blank = !values.title.trim() && !values.summary.trim() && !values.what.trim();
  const check = useTicketCheck(target?.base, blank ? null : body, deps);
  const checked = checkMarks(check);
  const { judged, messagesOf, marks } = checked;
  const errors = judged?.problems.length ?? 0;
  const held = blank || errors > 0;
  const summary = checkSummary(check);
  const input = (field: TextField, label: string, hint?: string, optional = false) => {
    const placeholder = template.hints[field];
    const props = {
      id: `new-${label}`, value: values[field], placeholder: Array.isArray(placeholder) ? placeholder.join("\n") : placeholder,
      onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setValues(previous => ({ ...previous, [field]: event.target.value })),
    };
    return <Field label={label} hint={hint} optional={optional} messages={messagesOf(label)} extra={field === "verify" ? " · one a line, run as written" : undefined}>
      {field === "title" ? <input {...props} {...marks(label, `${TICKET_INPUT} font-sans`)} /> :
        <textarea {...props} rows={field === "summary" || field === "what" || field === "why" ? 2 : 3} {...marks(label, `${TICKET_INPUT} resize-y ${field === "verify" ? "font-mono" : "font-sans"}`)} />}
    </Field>;
  };
  const save = () => {
    const entered: Entered = {
      values, criteria, estimate: estimateTyped ?? estimateDraft, dependsOn, dependency, uiChange, blastRadius,
      mockupLink, mockupBoards, approved, approvedEntered, approvedNote, evidence,
    };
    try {
      localStorage.setItem(draftKey(project), JSON.stringify({ body, entered, priority, savedAt: Date.now() }));
      setStoredApart(false);
      if (handed != null) void navigate({ to: "/tickets/$project/new", params: { project }, search: {}, replace: true });
      toast("Draft kept in this browser.");
    } catch {
      toast("This browser keeps no drafts.");
    }
  };
  /** Leaving the box sets it to the estimate it already stands for, which
   *  keeps what was typed; a step sets another and replaces it. */
  const draftEstimate = (next: string) => {
    setEstimateDraft(next);
    if (Number(next) !== estimate) setEstimateTyped(null);
  };
  const startOver = () => {
    clearDraft(project);
    restore(null);
    setProblems([]);
  };
  const file = async () => {
    if (!target || busy || held) return;
    setBusy(true);
    setProblems([]);
    const result = await fileTicket(target.base, body, priority, deps.fetch, "backlog");
    setBusy(false);
    if (!result.ok) {
      setProblems("problems" in result ? result.problems : [result.error]);
      return;
    }
    if (!storedApart) clearDraft(project);
    toast(`Filed ${result.ticket} in ${project} Backlog.`);
    void client.invalidateQueries({ queryKey: ["fleet"] });
    void client.invalidateQueries({ queryKey: ["route", target.base] });
    void navigate({ to: "/tickets/$project/$key", params: { project, key: result.ticket }, search: {} });
  };
  return (
    <div className="px-6 pb-8 pt-5 max-[720px]:px-4">
      <section aria-labelledby="page-title" className="mx-auto max-w-[1180px]">
        <nav aria-label="Breadcrumb" className="font-mono text-[12px] text-ink-3">
          <Link to="/tickets" search={{}} className={CRUMB_LINK}>Tickets</Link>{" / "}
          <Link to="/tickets" search={{ project }} className={CRUMB_LINK}>{project}</Link>{" / new"}
        </nav>
        <div className="mt-5"><PageHeader title="New ticket" /></div>
        {!target ? answered ? <div className="mt-6 font-sans text-[14px] text-ink-2">
          <p>{project} takes no tickets from the console: its board is on Linear, or its host has actions off.</p>
          <Link to="/tickets" search={{ project }} className="mt-3 inline-block text-act underline">Back to Tickets</Link>
        </div> : <p className="mt-6 text-ink-3">Loading project board…</p> : <>
          {restoredAt !== null && <p className="mt-5 flex flex-wrap items-center gap-2.5 font-sans text-[13px] text-ink-2">
            Draft from {formatClock(restoredAt)} restored.
            <Btn className={`${SMALL} ${GHOST}`} disabled={busy} onClick={startOver}>Start over</Btn>
          </p>}
          <div className="mt-6 grid min-w-0 items-start gap-6 min-[1100px]:grid-cols-[minmax(0,1fr)_300px]">
            <div className={FORM_CARD}>
              <Field label="Project" extra=" · Required">
                <div className="mt-1.5">
                  <Picker id="new-Project" label="Project" passPress value={project} disabled={busy} options={editable.map(row => ({ value: row.name, label: row.name }))} onPick={name => {
                    if (name === project) return;
                    setProblems([]);
                    void navigate({ to: "/tickets/$project/new", params: { project: name }, search: {} });
                  }} />
                </div>
              </Field>
              {input("title", "Title", "The outcome, as the board card says it.")}
              {input("summary", "Summary", "One or two sentences. Shown under the title on the card and in peek.")}
              <div className="grid gap-5 min-[720px]:grid-cols-2">
                {input("what", "What")}{input("why", "Why", undefined, true)}
              </div>
              {input("how", "How")}
              {input("inScope", "In scope", "One a line.")}
              {input("outOfScope", "Out of scope", "One a line.")}
              <CriteriaField criteria={criteria} onChange={setCriteria} marks={checked} />
              {input("verify", "Verify commands", "The implementer runs these before review; a red one fails the run.")}
              <div className="flex flex-wrap gap-6">
                <div onChange={event => setEstimateTyped((event.target as HTMLInputElement).value)}>
                  <EstimateField draft={estimateDraft} onDraft={draftEstimate} estimate={estimate} marks={checked} />
                </div>
                <PriorityField priority={priority} onChange={setPriority} />
                <DependsField dependsOn={dependsOn} onChange={next => setTemplate(previous => withField(previous, "dependsOn", next))} dependency={dependency} onDependency={setDependency} cards={cards} marks={checked} />
              </div>
              <div className="space-y-5">
                <div className="grid gap-5 min-[720px]:grid-cols-2">
                  <UiChangeField uiChange={uiChange} onChange={value => setTemplate(previous => withField(previous, "uiChange", value))} marks={checked} />
                  <BlastRadiusField blastRadius={blastRadius} onChange={value => setTemplate(previous => withField(previous, "blastRadius", value))} marks={checked} />
                </div>
                {uiChange === "major" && <>
                  <Field label="Mock-up link" extra=" for a UI change" hint="The design the implementer builds to and the reviewer compares against." messages={messagesOf("Mock-up link")}>
                    <input id="new-Mock-up link" {...marks("Mock-up link", TICKET_INPUT)} placeholder="https://…" value={mockupLink} onChange={event => setMockupLink(event.target.value)} />
                  </Field>
                  <div className="grid gap-5 min-[720px]:grid-cols-[200px_minmax(0,1fr)]">
                    <Field label="Approved on" messages={messagesOf("Approved on")}>
                      <input id="new-Approved on" type="date" {...marks("Approved on", `${TICKET_INPUT} font-mono`)} value={approved} onChange={event => { setApproved(event.target.value); setApprovedEntered(true); }} />
                    </Field>
                    <Field label="What was approved" messages={messagesOf("What was approved")}>
                      <input id="new-What was approved" {...marks("What was approved", `${TICKET_INPUT} font-sans`)} value={approvedNote} onChange={event => setApprovedNote(event.target.value)} />
                    </Field>
                  </div>
                  <Field label="Boards" optional hint="One image link a line." messages={messagesOf("Boards")}>
                    <textarea id="new-Boards" rows={3} {...marks("Boards", `${TICKET_INPUT} font-mono`)} value={mockupBoards} onChange={event => setMockupBoards(event.target.value)} />
                  </Field>
                </>}
              </div>
              <EvidenceField evidence={evidence} onChange={setEvidence} marks={checked} />
              {input("notes", "Implementation notes", "Files, helpers and constraints the implementer should know.", true)}
            </div>
            <aside aria-label="File ticket" className="min-w-0">
              <CheckerPanel summary={summary} marks={checked} />
              <div className={SAVE_CARD}>
                <div className="flex flex-wrap gap-2">
                  <Btn variant="primary" busy={busy} busyLabel="Filing…" disabled={held} onClick={() => void file()}>File ticket</Btn>
                  <Btn disabled={busy || ((priority === null || priority === 0 || priority === 2) && !FIELDS.some(field => values[field].trim()) && !criteria.some(value => value.trim()) && estimate === 25 && !dependsOn.length && !dependency.trim() && !uiChange && !blastRadius && !evidence.length)} onClick={save}>Save draft</Btn>
                </div>
                <p className="mt-3 font-sans text-[13px] text-ink-2">{fileNote(blank, errors, project)}</p>
                {problems.length > 0 && <ul role="alert" className="mt-4 space-y-2 text-[13px] text-bad [overflow-wrap:anywhere]">{problems.map((problem, index) => <li key={index}>{problem}</li>)}</ul>}
              </div>
            </aside>
          </div>
        </>}
      </section>
    </div>
  );
}
