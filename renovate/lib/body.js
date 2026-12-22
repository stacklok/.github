// Readers for the PR body Renovate writes. Release notes inside the body are
// upstream text, so each reader anchors on a part Renovate writes itself: the
// updates table right after its intro line, and the last Configuration section.

const TABLE_INTRO = "This PR contains the following updates:";
const REBASE_UNCHECKED = "- [ ] <!-- rebase-check -->";
const REBASE_CHECKED = "- [x] <!-- rebase-check -->";

function splitRow(line) {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split(/(?<!\\)\|/)
    .map((cell) => cell.trim());
}

// Returns the Update column of the updates table, one entry per row, or null
// when the body has no updates table or the table has no Update column.
export function updateTypes(body) {
  const start = (body ?? "").indexOf(TABLE_INTRO);
  if (start === -1) return null;
  const lines = body.slice(start + TABLE_INTRO.length).split("\n");
  const table = [];
  for (const line of lines) {
    if (line.trim().startsWith("|")) table.push(line);
    else if (table.length > 0 || line.trim() !== "") break;
  }
  if (table.length < 3) return null;
  const column = splitRow(table[0]).indexOf("Update");
  if (column === -1) return null;
  return table.slice(2).map((row) => splitRow(row)[column] ?? "");
}

// True when Renovate's own Configuration section says automerge is enabled.
// Renovate turns it off for a whole group when any update in it is not allowed.
export function automergeEnabled(body) {
  const start = (body ?? "").lastIndexOf("### Configuration");
  if (start === -1) return false;
  return /\*\*Automerge\*\*: Enabled\./.test(body.slice(start));
}

export function rebaseRequested(body) {
  return (body ?? "").includes(REBASE_CHECKED);
}

// Returns the body with the rebase checkbox ticked, or null when it has none.
export function tickRebase(body) {
  if (!(body ?? "").includes(REBASE_UNCHECKED)) return null;
  return body.replace(REBASE_UNCHECKED, REBASE_CHECKED);
}
