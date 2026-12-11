import { useContext, useId, useState } from "react";
import { Link } from "@tanstack/react-router";
import { fileTicket } from "../../lib/boardWrites";
import type { Severity } from "../../lib/findings";
import { useAction } from "../actions";
import { addressedFate, filedFate, type FindingRowView, type RowAction, type RowFate } from "../findings";
import { runPage } from "../run";
import { PollDepsContext } from "../scope";
import { Btn } from "./Btn";
import { ScoutThis } from "./ScoutThis";
import { FactIcon, FoldChevron, FolderIcon } from "./icons";
import { STATE_ICONS, TONE_TEXT } from "./StateDot";
import { useToast } from "./Toast";
import { TitleText } from "./TitleText";

const PILL: Record<Severity, { text: string; className: string }> = {
  must: { text: "P1", className: "bg-p1 text-p1-ink" },
  should: { text: "P2", className: "bg-p2 text-p2-ink" },
  nit: { text: "P3", className: "bg-p3 text-p3-ink" },
};

export function SeverityPill({ severity }: { severity: Severity }) {
  const pill = PILL[severity];
  return <span data-pill className={`px-1.5 py-[3px] font-mono text-[11px] font-semibold leading-none ${pill.className}`}>{pill.text}</span>;
}

const TAG = "inline-flex h-5 items-center rounded-[5px] px-[7px] font-sans text-[11.5px] font-semibold leading-none";

const TINT: Record<Severity, string> = {
  must: "bg-bad-wash text-bad-text",
  should: "bg-ask-wash text-ask-text",
  nit: "bg-selected text-ink-2",
};

function RowTag({ tag }: { tag: NonNullable<FindingRowView["tag"]> }) {
  if (!tag.filled) return <span data-tag className="font-mono text-[12px] text-ink-3">{tag.text}</span>;
  return <span data-tag className={`${TAG} ${TINT.nit}`}>{tag.text}</span>;
}

function FateWord({ fate }: { fate: RowFate }) {
  return (
    <span data-state={fate.state} className={`inline-flex shrink-0 items-center gap-[5px] font-sans text-[12.5px] ${TONE_TEXT[fate.tone]}`}>
      <svg viewBox="0 0 16 16" width={14} height={14} fill="none" stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" className="size-3.5 shrink-0">
        {STATE_ICONS[fate.state]}
      </svg>
      <span data-fate-word>{fate.word}</span>
    </span>
  );
}

const lastTwo = (path: string) => path.split("/").filter(Boolean).slice(-2).join("/");

const steeredFate = (ticket: string): RowFate => ({
  state: "running",
  word: "steered into the next run",
  line: `steered · ${ticket} reads it on its next run`,
  tone: "live",
});

/** What the row's action posts, held by the row so its pending post
 *  outlives a fold: a taken post sets `done` to the row's new fate over
 *  the `polled` fate line it replaced, until a poll reads another; a
 *  refusal says its reason in the toast and leaves the button enabled. */
function useRowAction(action: RowAction | null, polled: string) {
  const steer = useAction();
  const deps = useContext(PollDepsContext);
  const toast = useToast();
  const [filing, setFiling] = useState(false);
  const [taken, setTaken] = useState<{ fate: RowFate; over: string } | null>(null);
  const setDone = (fate: RowFate) => setTaken({ fate, over: polled });
  const busy = steer.isPending || filing;

  const press = async () => {
    if (action == null || busy || action.kind === "address") return;
    if (action.kind === "steer") {
      const said = `Steered ${action.ticket} with the finding.`;
      const body = { ticket: action.ticket, note: action.note, hint: false };
      const result = await steer.mutateAsync({ label: "Steer", base: action.base, route: "/actions/steer", body, said });
      if (result.ok) setDone(steeredFate(action.ticket));
      else toast(result.detail);
      return;
    }
    setFiling(true);
    const result = await fileTicket(action.base, action.body, null, deps.fetch, "backlog");
    setFiling(false);
    if (result.ok) {
      toast(`Filed ${result.ticket} in Backlog.`);
      setDone(filedFate(result.ticket));
    } else {
      toast("problems" in result ? (result.problems[0] ?? "The daemon refused the ticket.") : result.error);
    }
  };

  const address = async (by: string): Promise<boolean> => {
    if (action == null || action.kind !== "address" || busy) return false;
    const said = `Marked finding addressed by ${by}.`;
    const result = await steer.mutateAsync({
      label: "Mark addressed",
      base: action.base,
      route: "/actions/finding-address",
      body: { id: action.id, by },
      said,
    });
    if (result.ok) {
      setDone(addressedFate(by));
      return true;
    }
    toast(result.detail);
    return false;
  };

  return { busy, done: taken != null && taken.over === polled ? taken.fate : null, press, address };
}

function RowActionButton({ action, busy, press }: { action: Exclude<RowAction, { kind: "address" }>; busy: boolean; press: () => Promise<void> }) {
  const steering = action.kind === "steer";
  return (
    <Btn
      busy={busy}
      busyLabel={steering ? "Steering…" : "Filing…"}
      disabled={action.off != null}
      title={action.off ?? undefined}
      onClick={action.off != null ? undefined : () => void press()}
    >
      {steering ? "Steer into next run" : "File ticket"}
    </Btn>
  );
}

function AddressAction({
  off,
  busy,
  editing,
  refText,
  setEditing,
  setRefText,
  onSave,
}: {
  off: string | null;
  busy: boolean;
  editing: boolean;
  refText: string;
  setEditing: (open: boolean) => void;
  setRefText: (value: string) => void;
  onSave: (ref: string) => Promise<boolean>;
}) {
  if (!editing) {
    return (
      <Btn disabled={off != null} title={off ?? undefined} onClick={off != null ? undefined : () => setEditing(true)}>
        Mark addressed
      </Btn>
    );
  }
  const submit = async () => {
    const trimmed = refText.trim();
    if (trimmed === "" || busy) return;
    if (await onSave(trimmed)) {
      setEditing(false);
      setRefText("");
    }
  };
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
      className="flex flex-wrap items-center gap-2"
    >
      <input
        type="text"
        aria-label="Addressed by"
        autoFocus
        placeholder="Ticket key or commit SHA"
        value={refText}
        disabled={busy}
        onChange={(event) => setRefText(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Escape" && !busy) {
            event.preventDefault();
            setEditing(false);
          }
        }}
        className="field w-52 font-mono text-[13px]"
      />
      <Btn variant="primary" busy={busy} busyLabel="Saving…" disabled={refText.trim() === ""} onClick={() => void submit()}>
        Save
      </Btn>
      <Btn disabled={busy} onClick={() => setEditing(false)}>
        Cancel
      </Btn>
    </form>
  );
}

/** One finding, follow-up or advisory thread on a line that folds open to
 *  its text, place and fate, and its one action. A taken action's fate
 *  stands while the page is mounted. */
export function FindingRow({ row, showProject }: { row: FindingRowView; showProject: boolean }) {
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const [refText, setRefText] = useState("");
  const { busy, done, press, address } = useRowAction(row.action, row.fate.line);
  const body = useId();
  const fate = done ?? row.fate;
  return (
    <li data-finding-row className="border-t border-hair first:border-t-0">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={body}
        onClick={() => setOpen(!open)}
        className="my-0.5 flex min-h-10 w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-[7px] px-2.5 py-1.5 text-left transition-colors duration-(--motion-colour) hover:bg-hover"
      >
        <span className="text-ink-3"><FoldChevron open={open} /></span>
        <span className="flex w-24 shrink-0 items-center gap-1.5">
          {row.severity != null && <span data-severity className={`${TAG} ${TINT[row.severity]}`}>{PILL[row.severity].text}</span>}
          {row.tag && <RowTag tag={row.tag} />}
        </span>
        <span data-title className="min-w-0 flex-[1_1_260px] font-sans text-[14px] font-medium [overflow-wrap:anywhere] text-ink"><TitleText>{row.title}</TitleText></span>
        {showProject && (
          <span data-project className="inline-flex items-center gap-1.5 font-mono text-[12px] text-ink-2">
            <FolderIcon />
            {row.project}
          </span>
        )}
        {row.path != null && <span data-path className="min-w-0 font-mono text-[12px] [overflow-wrap:anywhere] text-ink-3">{lastTwo(row.path)}</span>}
        <FateWord fate={fate} />
      </button>
      <div id={body} hidden={!open} className="pb-3.5 pl-[152px] pr-2.5 pt-0.5 max-[720px]:pl-2.5">
        {open && (
          <div className="flex flex-wrap items-end justify-between gap-x-5 gap-y-2.5">
            <div className="min-w-0 font-sans text-[13.5px] leading-[1.5] [overflow-wrap:anywhere]">
              {row.text !== "" && <p data-text className="whitespace-pre-line text-ink-2">{row.text}</p>}
              <p data-place className="mt-1 font-mono text-[12px] text-ink-3">{row.place}</p>
              <p data-fate className={`mt-1 font-sans text-[12.5px] font-medium leading-[1.4] ${TONE_TEXT[fate.tone]}`}>
                {done == null ? fate.line : <span className="stamp">{fate.line}</span>}
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
              {row.run != null && (
                <Link {...runPage(row.project, row.run)} data-variant="quiet" className="btn h-7! rounded-[7px]! px-2.5! text-[12.5px]! no-underline">
                  Open run
                </Link>
              )}
              {row.action != null && done == null && (
                row.action.kind === "address" ? (
                  <AddressAction
                    off={row.action.off}
                    busy={busy}
                    editing={editing}
                    refText={refText}
                    setEditing={setEditing}
                    setRefText={setRefText}
                    onSave={address}
                  />
                ) : (
                  <RowActionButton action={row.action} busy={busy} press={press} />
                )
              )}
              {row.scout != null && <ScoutThis target={row.scout} />}
            </div>
          </div>
        )}
      </div>
    </li>
  );
}

/** A review round that raised nothing, and who reviewed it. */
export function CleanReviewLine({ ticket, round, reviewer }: { ticket: string; round: number; reviewer: string | null }) {
  return (
    <li data-clean className="flex items-baseline gap-2 px-2.5 py-1.5">
      <span className="self-center"><FactIcon ok /></span>
      <p className="min-w-0 font-sans text-[13px] text-ink-2 [overflow-wrap:anywhere]">
        <span data-sentence>{`${ticket} passed round ${round} with no findings.`}</span>
        {reviewer != null && <span data-reviewer className="ml-2 font-sans text-[12px] text-ink-3">reviewed by {reviewer}</span>}
      </p>
    </li>
  );
}
