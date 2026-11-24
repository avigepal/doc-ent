import { parseColumns, type SheetRows } from "../sheetOptions";
import { input, label, muted } from "../ui";

// Shown above the input while the Spreadsheet toggle is on. Both fields are optional: without
// columns the message decides them, and without a row choice the model does.
export function SpreadsheetOptions({
  columns,
  rows,
  onColumnsChange,
  onRowsChange,
}: {
  columns: string;
  rows: SheetRows;
  onColumnsChange: (value: string) => void;
  onRowsChange: (value: SheetRows) => void;
}) {
  const count = parseColumns(columns).length;
  return (
    <div className="mb-2 flex flex-wrap items-end gap-3">
      <label className="flex min-w-[240px] flex-1 flex-col gap-1">
        <span className={label}>Columns{count > 0 ? ` (${count})` : ""}</span>
        <input
          type="text"
          value={columns}
          onChange={(e) => onColumnsChange(e.target.value)}
          placeholder="e.g. Organisation, Registration no, FCRA status, Funding sources"
          title="Separate the column names with commas. They are used exactly as typed, in this order. Leave empty to let your message decide."
          className={`${input} w-full`}
        />
      </label>
      <label className="flex flex-col gap-1">
        <span className={label}>One row per</span>
        <select
          value={rows}
          onChange={(e) => onRowsChange(e.target.value as SheetRows)}
          title="Whether each document gives one row, or each thing found inside it (every invoice, every person) does"
          className={`${input} w-[200px]`}
        >
          <option value="">Decide from my message</option>
          <option value="document">Document</option>
          <option value="item">Item found in the documents</option>
        </select>
      </label>
      <p className={`basis-full text-[12px] ${muted}`}>
        A “Source” column with the file name is always added. Cells the documents don’t answer stay empty.
      </p>
    </div>
  );
}
