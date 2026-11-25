import { buttonSecondary } from "../ui";

/** The answers the file agent offers to its question; typing another one works too. */
export function AgentChoices({
  choices,
  disabled,
  onChoose,
}: {
  choices: string[];
  disabled: boolean;
  onChoose: (choice: string) => void;
}) {
  if (choices.length === 0) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2" role="group" aria-label="Answers">
      {choices.map((choice) => (
        <button
          key={choice}
          type="button"
          disabled={disabled}
          title={disabled ? "Wait for the current reply to finish" : undefined}
          onClick={() => onChoose(choice)}
          className={`${buttonSecondary} max-w-full break-words text-left`}
        >
          {choice}
        </button>
      ))}
    </div>
  );
}
