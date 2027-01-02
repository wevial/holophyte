import { useId, useRef, useState } from "react";
import { useAction, useInFlight } from "../actions";
import { Btn } from "./Btn";
import { ACTIONS_OFF_LINE, detailLine } from "./CardActions";
import { ConfirmDialog } from "./ConfirmDialog";

const STOP = "Stop";
const STOPPING = "Stopping…";
const STOP_ROUTE = "/actions/scout-stop";

/** Stop for a queued or live scout, or its live follow-up `pass`: a confirm that asks for a reason, then
 *  `POST /actions/scout-stop`; a refusal reads inside the confirm. A sent stop
 *  puts focus back on Stop and calls `onSent`. */
export function ScoutStop({ base, project, scout, pass, actions, onSent }: {
  base: string; project: string; scout: number; pass: number | null; actions: boolean; onSent: () => void;
}) {
  const action = useAction();
  // One helper's stop posts here too, with its `task`; it must not hold the scout's own.
  const waiting = useInFlight(base, STOP_ROUTE, { scout, task: undefined });
  const [stopping, setStopping] = useState(false);
  const [reason, setReason] = useState("");
  const reasonId = useId();
  const opener = useRef<HTMLButtonElement>(null);
  const refused = action.data != null && !action.data.ok ? action.data.detail : null;

  const open = () => {
    action.reset();
    setReason("");
    setStopping(true);
  };
  const keepRunning = () => {
    setStopping(false);
    opener.current?.focus();
  };
  const confirm = async () => {
    const result = await action.mutateAsync({
      label: STOP, base, route: STOP_ROUTE, body: { scout, note: reason.trim() }, said: `Stop sent to scout ${scout}.`,
    });
    if (!result.ok) return;
    setStopping(false);
    opener.current?.focus();
    onSent();
  };

  return (
    <div data-scout-stop className="flex shrink-0 flex-col items-end gap-2">
      <Btn ref={opener} variant="danger" disabled={!actions} title={actions ? undefined : ACTIONS_OFF_LINE} busy={waiting} busyLabel={STOPPING} onClick={open}>
        {STOP}
      </Btn>
      {stopping && (
        <ConfirmDialog
          label={`Stop · ${project}`}
          heading={`Stop scout ${scout}?`}
          confirm="Stop scout"
          busyLabel={STOPPING}
          busy={waiting}
          cancelLabel="Keep running"
          confirmVariant="danger-fill"
          confirmDisabled={reason.trim() === ""}
          onConfirm={() => void confirm()}
          onCancel={keepRunning}
          refusal={
            refused != null && (
              <p role="alert" className={`mt-3 text-bad ${detailLine}`}>
                {refused}
              </p>
            )
          }
        >
          <p className="m-0 mt-3 font-sans text-[14px] leading-[1.5] text-ink-2">
            {pass == null ? "Its lead and helpers stop now, and it writes no report." : `Pass ${pass} stops now. The report so far stays.`}
          </p>
          <label htmlFor={reasonId} className="mt-4 block font-sans text-[13px] font-semibold leading-none text-ink">
            Reason · saved with the scout
          </label>
          <textarea
            id={reasonId}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            rows={3}
            placeholder="Why stop it?"
            className="field mt-2 block w-full resize-y leading-[1.5]"
          />
        </ConfirmDialog>
      )}
    </div>
  );
}
