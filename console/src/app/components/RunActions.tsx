import { useContext, useId, useRef, useState, type ReactNode } from "react";
import { ROUTES } from "../../lib/actions";
import { ABORT, RESUME } from "../../lib/attention";
import { prLabel } from "../../lib/shipped";
import { useAction } from "../actions";
import { useTicket } from "../queries";
import { PollDepsContext } from "../scope";
import type { RunPage } from "../run";
import { Btn } from "./Btn";
import { ACTIONS_OFF_LINE, BUSY, detailLine } from "./CardActions";
import { ConfirmDialog } from "./ConfirmDialog";
import type { MenuItem } from "./MoreMenu";
import { RequeueForm } from "./RequeueForm";

const PAUSE = "Pause";
const REQUEUE = "Requeue";
const NOTE = "from the Run page";
const ENDED = new Set(["failed", "abandoned"]);
const PARKED = new Set(["parked", "on_ci", "ready_to_merge"]);

type Page = Extract<RunPage, { kind: "run" }>;
type Action = ReturnType<typeof useAction>;

const refusalOf = ({ data }: Action) => (data != null && !data.ok ? data.detail : null);

function labelsOf(page: Page, newest: boolean): string[] {
  const { run } = page.detail;
  if (page.state === "paused") return [RESUME];
  if (PARKED.has(page.state)) return run.ended_ms == null ? [ABORT] : [];
  if (page.liveRun != null) return page.liveRun.stop_requested == null ? [PAUSE, ABORT] : [];
  return ENDED.has(run.outcome ?? "") && newest && !page.liveTicket ? [REQUEUE] : [];
}

/** Pause, Abort, Resume or Requeue for the Run page's run, as its state
 *  allows, each posted through `useAction()`; Abort first asks for a
 *  reason in a confirm and Requeue for a note in its form. Pause and Abort
 *  each stay drawn until their own request is answered. A refusal reads
 *  under the buttons, or in the open confirm or requeue form. `after`
 *  follows the buttons, then `menu` drawn with the same actions as menu
 *  items. */
export function RunActions({ page, project, after, menu }: { page: Page; project: string; after?: ReactNode; menu: (items: MenuItem[]) => ReactNode }) {
  const pause = useAction();
  const abort = useAction();
  const action = useAction();
  const deps = useContext(PollDepsContext);
  const ticket = useTicket(page.base, page.detail.run.ticket, deps);
  const [aborting, setAborting] = useState(false);
  const [reason, setReason] = useState("");
  const [closing, setClosing] = useState(false);
  const [requeueing, setRequeueing] = useState(false);
  const reasonId = useId();
  const opener = useRef<HTMLButtonElement>(null);
  const requeueOpener = useRef<HTMLButtonElement>(null);
  const offered = labelsOf(page, ticket.isSuccess && ticket.data?.runs[0]?.run === page.detail.run.id);
  if (requeueing && !page.actions) setRequeueing(false);
  const { run } = page.detail;
  const actionOf = (label: string) => (label === PAUSE ? pause : label === ABORT ? abort : action);
  // A taken Pause or Abort ends the offer of both, which must not hide the other's wait, refusal or open confirm.
  const stopping = offered.length === 0 && page.liveRun != null;
  const held: Record<string, boolean> = {
    [PAUSE]: pause.isPending || (stopping && refusalOf(pause) != null),
    [ABORT]: abort.isPending || (stopping && (aborting || refusalOf(abort) != null)),
  };
  const labels = [PAUSE, ABORT, RESUME, REQUEUE].filter((label) => offered.includes(label) || held[label]);
  const busy = (label: string) => actionOf(label).isPending && actionOf(label).variables?.label === label;
  const blocked = (label: string) => label === PAUSE && abort.isPending && !pause.isPending;
  const refusals = [
    refusalOf(pause) != null && `Pause refused: ${refusalOf(pause)}`,
    refusalOf(abort) != null && !aborting && `Abort refused: ${refusalOf(abort)}`,
    refusalOf(action),
  ].filter((line) => typeof line === "string");

  const post = (label: string, route: string, body: Record<string, unknown>, said: string) =>
    actionOf(label).mutateAsync({ label, base: page.host.base, route, body, said });
  const dismissAnswered = () => {
    for (const each of [pause, abort, action]) if (!each.isPending) each.reset();
  };
  const press: Record<string, () => void> = {
    [PAUSE]: () => {
      dismissAnswered();
      void post(PAUSE, "/actions/pause", { run: run.id, note: NOTE }, `Pause requested for run ${run.id}.`);
    },
    [RESUME]: () => {
      dismissAnswered();
      void post(RESUME, "/actions/resume", { ticket: run.ticket, note: NOTE }, `Resumed ${run.ticket}.`);
    },
    [REQUEUE]: () => {
      dismissAnswered();
      setRequeueing(true);
    },
    [ABORT]: () => {
      dismissAnswered();
      setReason("");
      setClosing(false);
      setAborting(true);
    },
  };
  const keepRunning = () => {
    setAborting(false);
    opener.current?.focus();
  };
  const closeRequeue = () => {
    const inForm = document.activeElement?.closest("[data-requeue-form]") != null;
    setRequeueing(false);
    if (inForm) requeueOpener.current?.focus();
  };
  const requeue = async (body: Record<string, unknown>) => {
    const result = await post(REQUEUE, ROUTES[REQUEUE]!, body, `Requeued ${run.ticket}.`);
    if (result.ok) setRequeueing(false);
  };
  const pr = run.pr_url == null ? null : prLabel(run.pr_url);
  const close = pr != null && closing;
  const confirmAbort = async () => {
    const said = close ? `Aborted run ${run.id} and closed ${pr}.` : `Aborted run ${run.id}.`;
    const result = await post(ABORT, ROUTES[ABORT]!, { run: run.id, close, note: reason.trim() }, said);
    if (result.ok) setAborting(false);
  };
  const items: MenuItem[] = labels.map((label) => ({
    label,
    onSelect: press[label]!,
    disabled: !page.actions || actionOf(label).isPending || blocked(label),
    note: page.actions ? undefined : ACTIONS_OFF_LINE,
  }));
  const branch = run.branch == null ? "Its branch" : `The branch ${run.branch}`;
  const kept = close ? `${branch} is kept, ${pr} is closed` : pr == null ? `${branch} is kept` : `${branch} and ${pr} are kept`;

  return (
    <>
    {labels.length > 0 && (
    <div data-run-actions className="flex shrink-0 flex-col items-end gap-2">
      <div className="flex flex-wrap justify-end gap-2">
        {labels.map((label) => (
          <Btn
            key={label}
            ref={label === ABORT ? opener : label === REQUEUE ? requeueOpener : undefined}
            variant={label === PAUSE ? "quiet" : label === ABORT ? "danger" : "primary"}
            busy={busy(label)}
            busyLabel={BUSY[label]}
            disabled={!page.actions || blocked(label)}
            title={page.actions ? undefined : ACTIONS_OFF_LINE}
            onClick={press[label]}
          >
            {label}
          </Btn>
        ))}
      </div>
      {requeueing && (
        <RequeueForm
          ticket={run.ticket}
          busy={busy(REQUEUE)}
          refused={refusalOf(action)}
          onRequeue={(body) => void requeue(body)}
          onCancel={closeRequeue}
        />
      )}
      {!requeueing && refusals.map((line) => (
        <p key={line} role="status" data-action-detail className={`m-0 text-bad ${detailLine}`}>
          {line}
        </p>
      ))}
      {aborting && (
        <ConfirmDialog
          label={`Abort · ${project}`}
          heading={`Abort run ${run.id}?`}
          confirm={close ? `Abort run and close ${pr}` : "Abort run"}
          busyLabel={BUSY[ABORT]!}
          busy={abort.isPending}
          cancelLabel="Keep running"
          confirmVariant="danger-fill"
          confirmDisabled={reason.trim() === ""}
          onConfirm={() => void confirmAbort()}
          onCancel={keepRunning}
          refusal={
            refusalOf(abort) != null && (
              <p role="alert" className={`mt-3 text-bad ${detailLine}`}>
                {refusalOf(abort)}
              </p>
            )
          }
        >
          <p className="m-0 mt-3 font-sans text-[14px] leading-[1.5] text-ink-2">
            {page.stops} stops now. {kept}, and {run.ticket} waits for you to requeue it.
          </p>
          <label htmlFor={reasonId} className="mt-4 block font-sans text-[13px] font-semibold leading-none text-ink">
            Reason · saved with the run
          </label>
          <textarea
            id={reasonId}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            rows={3}
            placeholder="Why stop it?"
            className="field mt-2 block w-full resize-y leading-[1.5]"
          />
          {pr != null && (
            <label className="mt-3 flex min-h-10 items-center gap-2 font-sans text-[14px] leading-[1.5] text-ink-2">
              <input type="checkbox" checked={closing} onChange={(event) => setClosing(event.target.checked)} className="m-0 accent-bad" />
              Close {pr}
            </label>
          )}
        </ConfirmDialog>
      )}
    </div>
    )}
    {after}
    {menu(items)}
    </>
  );
}
