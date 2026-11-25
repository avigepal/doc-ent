import { Check, ChevronDown, ChevronRight, Loader2, X } from "lucide-react";
import { useState } from "react";
import type { AgentStep } from "../api/client";
import { muted } from "../ui";

const STATE_TEXT = { running: "in progress", done: "done", failed: "didn't work" } as const;

function StepIcon({ state }: { state: AgentStep["state"] }) {
  if (state === "running") return <Loader2 size={13} className="shrink-0 animate-spin text-[var(--index)]" aria-hidden="true" />;
  if (state === "failed") return <X size={13} className="shrink-0 text-[var(--danger)]" aria-hidden="true" />;
  return <Check size={13} className="shrink-0 text-[var(--index)]" aria-hidden="true" />;
}

/** What the file agent did, one line per step: open while it works, then folded to "4 steps". */
export function AgentSteps({ steps, pending }: { steps: AgentStep[]; pending: boolean }) {
  const [open, setOpen] = useState(false);
  if (steps.length === 0) return null;
  const shown = pending || open;
  const Arrow = open ? ChevronDown : ChevronRight;
  return (
    <div className="mt-2">
      {!pending && (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className={`inline-flex cursor-pointer items-center gap-1 rounded text-[12px] transition-colors hover:text-[var(--ink)] ${muted}`}
        >
          <Arrow size={13} aria-hidden="true" /> {steps.length} {steps.length === 1 ? "step" : "steps"}
        </button>
      )}
      {shown && (
        <ol className="mt-1.5 space-y-1">
          {steps.map((step) => {
            // a step still "running" in a reply that has ended was cut off (Stop, or an error)
            const cutOff = !pending && step.state === "running";
            const state = cutOff ? "failed" : step.state;
            return (
              <li key={step.id} className={`flex items-start gap-2 text-[13px] ${muted}`}>
                <span className="mt-[3px]">
                  <StepIcon state={state} />
                </span>
                <span className="min-w-0 break-words">
                  {step.text}
                  {state === "failed" ? (
                    <span> ({cutOff ? "stopped" : STATE_TEXT.failed})</span>
                  ) : (
                    <span className="sr-only"> ({STATE_TEXT[state]})</span>
                  )}
                </span>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
