import type { WorkspaceChangeSummary, WorkspaceFileChange } from "./types";

export type WorkspaceChangeLineClass =
  | "addition"
  | "context"
  | "deletion"
  | "hunk"
  | "meta";

export function getChangedFileCount(summary: WorkspaceChangeSummary) {
  return (
    summary.created +
    summary.modified +
    summary.deleted +
    summary.symlink_created
  );
}

export function getWorkspaceChangeBadgeLabel(summary: WorkspaceChangeSummary) {
  const count = getChangedFileCount(summary);
  return `${count} ${count === 1 ? "file" : "files"} changed +${summary.additions} -${summary.deletions}`;
}

/**
 * Classify one unified-diff line. `inHunk` must be true once the diff's first
 * "@@" line has been seen; to render a whole diff, use
 * `classifyWorkspaceDiffLines`, which tracks that for you.
 */
export function getWorkspaceChangeLineClass(
  line: string,
  inHunk: boolean,
): WorkspaceChangeLineClass {
  if (line.startsWith("@@")) {
    return "hunk";
  }
  // Unified-diff file headers are "+++ " / "--- " with a trailing space, and
  // they only appear before the first hunk. Inside a hunk the same prefix is
  // content: deleting the SQL comment "-- get users" yields "--- get users".
  if (!inHunk && (line.startsWith("+++ ") || line.startsWith("--- "))) {
    return "meta";
  }
  if (line.startsWith("+")) {
    return "addition";
  }
  if (line.startsWith("-")) {
    return "deletion";
  }
  return "context";
}

/**
 * Classify every line of one file's unified diff, tracking whether a hunk has
 * started.
 *
 * The backend writes `path` verbatim into the "--- a<path>" and "+++ b<path>"
 * headers, so a POSIX filename that contains a newline spreads each header over
 * several lines, and a continuation such as "@@ notes.sql" would otherwise open
 * a hunk before the real "+++" header. When the diff starts with exactly the
 * headers built from `path`, every one of those lines is a header. Otherwise
 * the headers are recognized by their "--- " / "+++ " prefix before the first
 * "@@", as for any single-line header.
 */
export function classifyWorkspaceDiffLines(
  lines: readonly string[],
  path: string,
): { line: string; lineClass: WorkspaceChangeLineClass }[] {
  const headers = `--- a${path}\n+++ b${path}`.split("\n");
  const headerCount = headers.every((header, index) => lines[index] === header)
    ? headers.length
    : 0;
  let inHunk = false;
  return lines.map((line, index) => {
    if (index < headerCount) {
      return { line, lineClass: "meta" };
    }
    const lineClass = getWorkspaceChangeLineClass(line, inHunk);
    if (lineClass === "hunk") {
      inHunk = true;
    }
    return { line, lineClass };
  });
}

export function sortWorkspaceChanges(files: WorkspaceFileChange[]) {
  // `symlink_created` shares modified's rank: it is a distinct change kind
  // (a symlink replacing a file) that otherwise renders like a modification
  // (see StatusIcon / statusLabel). This `satisfies Record<...>` guard forces
  // every WorkspaceChangeStatus variant to have a rank, so adding a new status
  // without updating this table is a compile error instead of a silent NaN
  // from an unranked lookup (which broke Array#sort's ordering contract).
  const statusRank = {
    created: 0,
    modified: 1,
    symlink_created: 1,
    deleted: 2,
  } satisfies Record<WorkspaceFileChange["status"], number>;

  return [...files].sort((left, right) => {
    const rankDiff = statusRank[left.status] - statusRank[right.status];
    if (rankDiff !== 0) {
      return rankDiff;
    }
    return left.path.localeCompare(right.path);
  });
}
