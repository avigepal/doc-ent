import type { LucideIcon } from "lucide-react";

// Written out in full (not built from the tone name) so Tailwind can see every class.
// Off: a neutral button with its icon in the mode colour. On: a solid fill in the mode colour,
// so the active mode is obvious at a glance. Every toggle has the same height and padding.
const TONE = {
  edit: {
    on: "border-[var(--edit)] bg-[var(--edit)] text-[var(--surface)]",
    off: "border-[var(--line-strong)] bg-[var(--surface)] text-[var(--ink)] hover:border-[var(--edit)] hover:bg-[var(--edit-soft)]",
    icon: "text-[var(--edit)]",
  },
  report: {
    on: "border-[var(--report)] bg-[var(--report)] text-[var(--surface)]",
    off: "border-[var(--line-strong)] bg-[var(--surface)] text-[var(--ink)] hover:border-[var(--report)] hover:bg-[var(--report-soft)]",
    icon: "text-[var(--report)]",
  },
  correlate: {
    on: "border-[var(--index)] bg-[var(--index)] text-[var(--surface)]",
    off: "border-[var(--line-strong)] bg-[var(--surface)] text-[var(--ink)] hover:border-[var(--index)] hover:bg-[var(--index-soft)]",
    icon: "text-[var(--index)]",
  },
  sheet: {
    on: "border-[var(--xlsx)] bg-[var(--xlsx)] text-[var(--surface)]",
    off: "border-[var(--line-strong)] bg-[var(--surface)] text-[var(--ink)] hover:border-[var(--xlsx)] hover:bg-[var(--xlsx-soft)]",
    icon: "text-[var(--xlsx)]",
  },
} as const;

/** A mode switch for the next message (Edit file, Full report), colored by mode.
 * Unavailable when there is nothing for the mode to work on. */
export function ModeToggle({
  label,
  Icon,
  tone,
  help,
  on,
  disabled,
  disabledReason,
  onToggle,
}: {
  label: string;
  Icon: LucideIcon;
  tone: keyof typeof TONE;
  help: string;
  on: boolean;
  disabled: boolean;
  disabledReason: string;
  onToggle: () => void;
}) {
  // a chosen mode stays shown as chosen while it can't be clicked (a reply is running)
  const active = on;
  const palette = TONE[tone];
  return (
    <button
      type="button"
      onClick={onToggle}
      disabled={disabled}
      aria-pressed={active}
      aria-label={label}
      title={disabled ? disabledReason : help}
      className={`inline-flex h-8 shrink-0 cursor-pointer items-center gap-2 rounded-md border px-3 text-[13px] font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--index)] disabled:cursor-not-allowed ${
        active
          ? `${palette.on} disabled:opacity-80`
          : `${palette.off} disabled:border-[var(--line)] disabled:bg-[var(--surface)] disabled:text-[var(--ink-soft)]`
      }`}
    >
      <Icon size={14} aria-hidden="true" className={active ? "text-[var(--surface)]" : palette.icon} />
      {label}
    </button>
  );
}
