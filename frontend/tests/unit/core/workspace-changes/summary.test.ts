import { describe, expect, test } from "@rstest/core";

import {
  classifyWorkspaceDiffLines,
  getChangedFileCount,
  getWorkspaceChangeBadgeLabel,
  getWorkspaceChangeLineClass,
  sortWorkspaceChanges,
} from "@/core/workspace-changes/summary";
import type {
  WorkspaceChangesResponse,
  WorkspaceFileChange,
} from "@/core/workspace-changes/types";

function makeFileChange(
  overrides: Partial<WorkspaceFileChange> &
    Pick<WorkspaceFileChange, "path" | "status">,
): WorkspaceFileChange {
  return {
    root: "workspace",
    binary: false,
    sensitive: false,
    size_before: null,
    size_after: null,
    sha256_before: null,
    sha256_after: null,
    diff: "",
    diff_truncated: false,
    diff_unavailable_reason: null,
    additions: 0,
    deletions: 0,
    symlink: false,
    symlink_target_before: null,
    symlink_target_after: null,
    ...overrides,
  };
}

const changes: WorkspaceChangesResponse = {
  available: true,
  version: 1,
  summary: {
    created: 1,
    modified: 2,
    deleted: 0,
    symlink_created: 0,
    additions: 12,
    deletions: 3,
    truncated: false,
  },
  files: [],
  limits: {},
};

describe("workspace change summary helpers", () => {
  test("counts created, modified, and deleted files", () => {
    expect(getChangedFileCount(changes.summary)).toBe(3);
  });

  test("counts a symlink replacing a file (the only change in a symlink-only run)", () => {
    // Regression: getChangedFileCount previously summed only
    // created + modified + deleted, so a run whose sole change was a
    // symlink replacing a file (reported as `symlink_created`, not
    // `deleted`) produced a count of 0 and the workspace-changes badge
    // was hidden entirely -- the opposite of surfacing the change.
    expect(
      getChangedFileCount({
        created: 0,
        modified: 0,
        deleted: 0,
        symlink_created: 1,
        additions: 0,
        deletions: 0,
        truncated: false,
      }),
    ).toBe(1);
  });

  test("formats the compact badge label", () => {
    expect(getWorkspaceChangeBadgeLabel(changes.summary)).toBe(
      "3 files changed +12 -3",
    );
  });

  test("classifies unified diff lines", () => {
    expect(getWorkspaceChangeLineClass("+new line", true)).toBe("addition");
    expect(getWorkspaceChangeLineClass("-old line", true)).toBe("deletion");
    expect(getWorkspaceChangeLineClass("@@ -1 +1 @@", false)).toBe("hunk");
    expect(getWorkspaceChangeLineClass(" unchanged", true)).toBe("context");
    expect(getWorkspaceChangeLineClass("+++ b/file.md", false)).toBe("meta");
    expect(getWorkspaceChangeLineClass("--- a/file.md", false)).toBe("meta");
  });

  test("treats content lines beginning with +++/--- as add/remove, not meta", () => {
    expect(getWorkspaceChangeLineClass("+++foo", true)).toBe("addition");
    expect(getWorkspaceChangeLineClass("---bar", true)).toBe("deletion");
    expect(getWorkspaceChangeLineClass("+++ counter", true)).toBe("addition");
    expect(getWorkspaceChangeLineClass("--- get users", true)).toBe("deletion");
  });

  test("treats hunk lines that look like file headers as add/remove", () => {
    // Deleting the SQL comment "-- get users" and adding "++ counter" give the
    // hunk lines "--- get users" and "+++ counter". Only the two lines before
    // the first "@@" are file headers (the backend counts lines the same way).
    const diff = [
      "--- a/q.sql",
      "+++ b/q.sql",
      "@@ -1,2 +1,2 @@",
      "--- get users",
      " SELECT 1",
      "+++ counter",
      // A later hunk must keep treating these prefixes as content.
      "@@ -10,2 +10,2 @@",
      "--- old note",
      "+++ new note",
    ];

    expect(
      classifyWorkspaceDiffLines(diff, "/q.sql").map(
        ({ lineClass }) => lineClass,
      ),
    ).toEqual([
      "meta",
      "meta",
      "hunk",
      "deletion",
      "context",
      "addition",
      "hunk",
      "deletion",
      "addition",
    ]);
  });

  test("treats every line of a header split by a newline in the path as meta", () => {
    // The backend writes the path verbatim into both headers, so the POSIX
    // filename "query\n@@ notes.sql" gives two-line headers. Its "@@ notes.sql"
    // continuation must not open a hunk before the real "+++" header.
    const path = "/workspace/query\n@@ notes.sql";
    const diff = [
      "--- a/workspace/query",
      "@@ notes.sql",
      "+++ b/workspace/query",
      "@@ notes.sql",
      "@@ -1 +1 @@",
      "-select 1",
      "+select 2",
    ];

    expect(
      classifyWorkspaceDiffLines(diff, path).map(({ lineClass }) => lineClass),
    ).toEqual(["meta", "meta", "meta", "meta", "hunk", "deletion", "addition"]);
  });

  test("keeps header lines meta when the path imitates diff syntax", () => {
    const path = "/w/x\n--- y\n+++ z\n@@ -1 +1 @@\n-old\n+new\n ctx\n";
    const headers = `--- a${path}\n+++ b${path}`.split("\n");
    const diff = [
      ...headers,
      "@@ -1,2 +1,2 @@",
      "--- get users",
      " ctx",
      "+++ counter",
    ];

    const classes = classifyWorkspaceDiffLines(diff, path).map(
      ({ lineClass }) => lineClass,
    );

    expect(headers).toHaveLength(16);
    expect(classes.slice(0, 16)).toEqual(Array<string>(16).fill("meta"));
    expect(classes.slice(16)).toEqual([
      "hunk",
      "deletion",
      "context",
      "addition",
    ]);
  });

  test("falls back to prefix headers when the diff does not start with the path's headers", () => {
    // A header written another way (here, quoted) is still recognized before
    // the first "@@", and hunk lines that look like headers stay content.
    const diff = [
      '--- "a/w/q.sql"',
      '+++ "b/w/q.sql"',
      "@@ -1 +1 @@",
      "--- get users",
      "+++ counter",
    ];

    expect(
      classifyWorkspaceDiffLines(diff, "/w/q.sql").map(
        ({ lineClass }) => lineClass,
      ),
    ).toEqual(["meta", "meta", "hunk", "deletion", "addition"]);
  });

  test("classifies random difflib-shaped diffs by structure, whatever the path and content", () => {
    // Mirrors difflib.unified_diff(lineterm=""): two headers with the path
    // inserted verbatim, then hunks whose body lines are one prefix character
    // plus a content line (content never contains a newline). Paths and
    // content are built from fragments that imitate diff syntax.
    const fragments = [
      "\n",
      "--- ",
      "+++ ",
      "@@ ",
      "@@ -1 +1 @@",
      "-",
      "+",
      " ",
      "a",
      "b/",
      "q.sql",
      "\t",
      "\r",
    ];
    // xorshift32 with a fixed seed, so every run checks the same cases.
    let seed = 8065;
    const random = (limit: number) => {
      seed ^= seed << 13;
      seed ^= seed >>> 17;
      seed ^= seed << 5;
      return (seed >>> 0) % limit;
    };
    const text = (maxFragments: number, allowNewline: boolean) => {
      let result = "";
      for (let index = random(maxFragments + 1); index > 0; index--) {
        const fragment = fragments[random(fragments.length)]!;
        result += !allowNewline && fragment === "\n" ? "x" : fragment;
      }
      return result;
    };

    for (let run = 0; run < 500; run++) {
      const path = `/workspace/${text(6, true)}`;
      const lines = [`--- a${path}`, `+++ b${path}`].join("\n").split("\n");
      const expected: string[] = lines.map(() => "meta");
      for (let hunk = 1 + random(3); hunk > 0; hunk--) {
        lines.push(`@@ -${1 + random(50)},3 +${1 + random(50)},3 @@`);
        expected.push("hunk");
        for (let body = 1 + random(6); body > 0; body--) {
          const [prefix, lineClass] = (
            [
              [" ", "context"],
              ["-", "deletion"],
              ["+", "addition"],
            ] as const
          )[random(3)]!;
          lines.push(prefix + text(4, false));
          expected.push(lineClass);
        }
      }

      expect(
        classifyWorkspaceDiffLines(lines, path).map(
          ({ lineClass }) => lineClass,
        ),
      ).toEqual(expected);
    }
  });

  test("ranks a symlink-created entry with modified files, not before created or after deleted", () => {
    // Regression: statusRank previously had no "symlink_created" entry, so
    // `statusRank[left.status] - statusRank[right.status]` was NaN for any
    // comparison involving a symlink-created file -- violating Array#sort's
    // consistency contract instead of producing a deterministic order.
    const files = [
      makeFileChange({ path: "z-deleted.txt", status: "deleted" }),
      makeFileChange({ path: "m-symlink.txt", status: "symlink_created" }),
      makeFileChange({ path: "a-created.txt", status: "created" }),
    ];

    const sorted = sortWorkspaceChanges(files);

    expect(sorted.map((file) => file.path)).toEqual([
      "a-created.txt",
      "m-symlink.txt",
      "z-deleted.txt",
    ]);
  });

  test("breaks ties between modified and symlink-created entries by path", () => {
    const files = [
      makeFileChange({ path: "z.txt", status: "modified" }),
      makeFileChange({ path: "a.txt", status: "symlink_created" }),
    ];

    const sorted = sortWorkspaceChanges(files);

    expect(sorted.map((file) => file.path)).toEqual(["a.txt", "z.txt"]);
  });
});
