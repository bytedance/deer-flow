import type { Message } from "@langchain/langgraph-sdk";
import { describe, expect, test } from "@rstest/core";

import { getIntermediateOutputVersionsByRun } from "@/core/messages/artifact-presentation";
import {
  getChangedFileCount,
  getWorkspaceChangeBadgeLabel,
  getWorkspaceChangeLineClass,
  inlineWorkspaceChanges,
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
    expect(getWorkspaceChangeLineClass("+new line")).toBe("addition");
    expect(getWorkspaceChangeLineClass("-old line")).toBe("deletion");
    expect(getWorkspaceChangeLineClass("@@ -1 +1 @@")).toBe("hunk");
    expect(getWorkspaceChangeLineClass(" unchanged")).toBe("context");
    expect(getWorkspaceChangeLineClass("+++ b/file.md")).toBe("meta");
    expect(getWorkspaceChangeLineClass("--- a/file.md")).toBe("meta");
  });

  test("treats content lines beginning with +++/--- as add/remove, not meta", () => {
    expect(getWorkspaceChangeLineClass("+++foo")).toBe("addition");
    expect(getWorkspaceChangeLineClass("---bar")).toBe("deletion");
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

describe("intermediate artifact presentation", () => {
  const path = "/mnt/user-data/outputs/result.xml";
  const hash = "a".repeat(64);
  const otherPath = "/mnt/user-data/outputs/another.xml";

  function evidence(runId: string, hashValue: string, id = "same"): Message[] {
    return [
      {
        type: "ai",
        run_id: runId,
        content: "",
        tool_calls: [
          {
            name: "present_files",
            id,
            args: {
              filepaths: [path],
              intermediate_sha256: { [path]: hashValue },
            },
          },
        ],
      },
      {
        type: "tool",
        run_id: runId,
        tool_call_id: id,
        name: "present_files",
        content:
          "Registered intermediate outputs; final files presented if any",
        additional_kwargs: {
          deerflow_intermediate_artifacts: [{ path, sha256: hashValue }],
        },
      },
    ] as unknown as Message[];
  }

  test("only folds explicitly marked exact versions within their own run; audit data stays intact", () => {
    const preview = makeFileChange({
      path,
      status: "created",
      sha256_after: hash,
    });
    const independent = makeFileChange({
      path: otherPath,
      status: "created",
      sha256_after: hash,
    });
    const fresh = makeFileChange({
      path,
      status: "modified",
      sha256_after: "b".repeat(64),
    });
    const files = [preview, independent];
    const versions = getIntermediateOutputVersionsByRun(
      evidence("delivery", hash),
    );
    expect(inlineWorkspaceChanges(files, versions.get("delivery"))).toEqual([
      independent,
    ]);
    expect(files).toEqual([preview, independent]);
    expect(inlineWorkspaceChanges(files, versions.get("later"))).toBe(files);
    expect(inlineWorkspaceChanges([fresh], versions.get("delivery"))).toEqual([
      fresh,
    ]);
    expect(
      inlineWorkspaceChanges(
        [makeFileChange({ path, status: "deleted" })],
        versions.get("delivery"),
      ),
    ).toHaveLength(1);
  });

  test("missing, rejected, ambiguous and unrelated receipts cannot fold audit rows", () => {
    const file = makeFileChange({
      path,
      status: "created",
      sha256_after: hash,
    });
    const [call, result] = evidence("delivery", hash);
    for (const messages of [
      [call!],
      [call!, { ...result!, status: "error" } as Message],
      [call!, { ...result!, run_id: "unrelated" } as unknown as Message],
      [call!, result!, result!],
    ]) {
      expect(
        inlineWorkspaceChanges(
          [file],
          getIntermediateOutputVersionsByRun(messages).get("delivery"),
        ),
      ).toEqual([file]);
    }
  });

  test("reused provider IDs cannot attach a different run's mark", () => {
    const messages = [
      ...evidence("child", hash),
      ...evidence("parent", "b".repeat(64)),
    ];
    const versions = getIntermediateOutputVersionsByRun(messages);
    expect(versions.get("child")?.get(path)).toEqual(new Set([hash]));
    expect(versions.get("parent")?.get(path)).toEqual(
      new Set(["b".repeat(64)]),
    );
  });
});
