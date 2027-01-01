import { useMutationState, useQueryClient, type Mutation } from "@tanstack/react-query";
import { useContext, useId, useRef, useState, type ReactNode } from "react";
import { ROUTES, type ActionResult } from "../../lib/actions";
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

type Sent = Parameters<ReturnType<typeof useAction>["mutateAsync"]>[0];

const refusalOf = ({ data }: { data?: ActionResult }) => (data != null && !data.ok ? data.detail : null);

/** The latest `label` request for `run` at `base`, sent through
 *  `useAction()` but read from the mutation cache, so it is still known
 *  when the operator leaves the page and returns. */
function useStopRequest(label: string, base: string, run: number) {
  const { mutateAsync } = useAction();
  const cache = useQueryClient().getMutationCache();
  const predicate = ({ state }: Mutation<any, any, any, any>) => {
    const sent = state.variables as Sent | undefined;
    return sent?.label === label && sent.base === base && sent.body.run === run;
  };
  const latest = useMutationState({ filters: { predicate } }).at(-1);
  const reset = () => {
    for (const each of cache.findAll({ predicate })) if (each.state.status !== "pending") cache.remove(each);
  };
  return {
    isPending: latest?.status === "pending",
    variables: latest?.variables as Sent | undefined,
    data: latest?.data as ActionResult | undefined,
    mutateAsync,
    reset,
  };
}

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
 *  each stay drawn until their own request is answered, even when the page
 *  is left and opened again meanwhile. A refusal reads under the buttons,
 *  or in the open confirm or requeue form. `after` follows the buttons,
 *  then `menu` drawn with the same actions as menu items. */
export function RunActions({ page, project, after, menu }: { page: Page; project: string; after?: ReactNode; menu: (items: MenuItem[]) => ReactNode }) {
  const pause = useStopRequest(PAUSE, page.host.base, page.detail.run.id);
  const abort = useStopRequest(ABORT, page.host.base, page.detail.run.id);
  const action = useAction();
  const deps = useContext(PollDepsContext);
  const ticket = useTicket(page.base, page.detail.run.ticket, deps);
  const [aborting, setAborting] = useState(false);
  const [reason, setReason] = useState("");
  const [closing, setClosing] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [abortedLive, setAbortedLive] = useState(page.liveRun != null);
  const [requeueing, setRequeueing] = useState(false);
  const reasonId = useId();
  const opener = useRef<HTMLButtonElement>(null);
  const requeueOpener = useRef<HTMLButtonElement>(null);
  const offered = labelsOf(page, ticket.isSuccess && ticket.data?.runs[0]?.run === page.detail.run.id);
  if (requeueing && !page.actions) setRequeueing(false);
  const { run } = page.detail;
  const actionOf = (label: string) => (label === PAUSE ? pause : label === ABORT ? abort : action);
  // A recorded stop ends the offer of both, but an Abort may still replace a Pause or be retried; a Pause may not replace an Abort.
  const stopping = offered.length === 0 && page.liveRun != null;
  const held: Record<string, boolean> = {
    [PAUSE]: pause.isPending || (abort.isPending && abortedLive),
    [ABORT]: abort.isPending || (stopping && (refusalOf(abort) != null || retrying || (pause.isPending && page.liveRun?.stop_action === "pause"))),
  };
  const labels = [PAUSE, ABORT, RESUME, REQUEUE].filter((label) => offered.includes(label) || held[label]);
  const confirming = aborting && (labels.includes(ABORT) || refusalOf(abort) != null);
  // A run being parked leaves the live list before its detail says so; that gap only hides the confirm.
  if (aborting && !confirming && (offered.length > 0 || page.liveRun != null)) setAborting(false);
  const busy = (label: string) => actionOf(label).isPending && actionOf(label).variables?.label === label;
  const blocked = (label: string) => label === PAUSE && abort.isPending && !pause.isPending;
  const pauseRefused = refusalOf(pause) == null ? null : `Pause refused: ${refusalOf(pause)}`;
  const abortRefused = refusalOf(abort) == null ? null : `Abort refused: ${refusalOf(abort)}`;
  const stopRefusals = [pauseRefused, abortRefused].filter((line) => line != null);
  const refusals = [...(confirming ? [] : stopRefusals), requeueing ? null : refusalOf(action)].filter((line) => line != null);

  const post = (label: string, route: string, body: Record<string, unknown>, said: string) =>
    actionOf(label).mutateAsync({ label, base: page.host.base, route, body, said });
  const handlers: Record<string, () => void> = {
    [PAUSE]: () => void post(PAUSE, "/actions/pause", { run: run.id, note: NOTE }, `Pause requested for run ${run.id}.`),
    [RESUME]: () => void post(RESUME, "/actions/resume", { ticket: run.ticket, note: NOTE }, `Resumed ${run.ticket}.`),
    [REQUEUE]: () => setRequeueing(true),
    [ABORT]: () => {
      setReason("");
      setClosing(false);
      if (abortRefused != null) setRetrying(true);
      setAborting(true);
    },
  };
  const press = (label: string) => {
    for (const each of [pause, abort, action]) if (!each.isPending) each.reset();
    handlers[label]!();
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
    setAbortedLive(page.liveRun != null);
    const result = await post(ABORT, ROUTES[ABORT]!, { run: run.id, close, note: reason.trim() }, said);
    if (!result.ok) return;
    setAborting(false);
    setRetrying(false);
  };
  const items: MenuItem[] = labels.map((label) => ({
    label,
    onSelect: () => press(label),
    disabled: !page.actions || actionOf(label).isPending || blocked(label),
    note: page.actions ? undefined : ACTIONS_OFF_LINE,
  }));
  const branch = run.branch == null ? "Its branch" : `The branch ${run.branch}`;
  const kept = close ? `${branch} is kept, ${pr} is closed` : pr == null ? `${branch} is kept` : `${branch} and ${pr} are kept`;

  return (
    <>
    {(labels.length > 0 || stopRefusals.length > 0) && (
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
            onClick={() => press(label)}
          >
            {label}
          </Btn>
        ))}
      </div>
      {requeueing && labels.length > 0 && (
        <RequeueForm
          ticket={run.ticket}
          busy={busy(REQUEUE)}
          refused={refusalOf(action)}
          onRequeue={(body) => void requeue(body)}
          onCancel={closeRequeue}
        />
      )}
      {refusals.map((line) => (
        <p key={line} role="status" data-action-detail className={`m-0 text-bad ${detailLine}`}>
          {line}
        </p>
      ))}
      {confirming && (
        <ConfirmDialog
          label={`Abort · ${project}`}
          heading={`Abort run ${run.id}?`}
          confirm={close ? `Abort run and close ${pr}` : "Abort run"}
          busyLabel={BUSY[ABORT]!}
          busy={abort.isPending}
          cancelLabel="Keep running"
          confirmVariant="danger-fill"
          confirmDisabled={reason.trim() === "" || !labels.includes(ABORT)}
          onConfirm={() => void confirmAbort()}
          onCancel={keepRunning}
          refusal={stopRefusals.map((line) => (
            <p key={line} role="alert" className={`mt-3 text-bad ${detailLine}`}>
              {line}
            </p>
          ))}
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
