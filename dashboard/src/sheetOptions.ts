// The Spreadsheet toggle's options (components/SpreadsheetOptions.tsx), as sent with the message.

export type SheetRows = "" | "document" | "item";

/** What the Spreadsheet toggle sends with the message: the columns as typed, and what a row is. */
export type SheetOptions = { columns: string[]; rows?: "document" | "item" };

/** Column names from the text box: separated by commas or new lines, blanks dropped. */
export function parseColumns(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((c) => c.trim())
    .filter(Boolean);
}

export function sheetOptions(columnsText: string, rows: SheetRows): SheetOptions | undefined {
  const columns = parseColumns(columnsText);
  if (columns.length === 0 && !rows) return undefined;
  return { columns, rows: rows || undefined };
}
