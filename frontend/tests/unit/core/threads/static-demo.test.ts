import { execFileSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import { pathToFileURL } from "node:url";

import { describe, expect, it } from "@rstest/core";

import { demoDirectoryName } from "@/core/threads/demo-directory.js";
import {
  DEMO_THREAD_IDS,
  isDemoThreadId,
  pathOfPublicDemoThread,
  resolveStaticDemoArtifact,
  STATIC_DEMO_ARTIFACTS,
} from "@/core/threads/static-demo";

function listFiles(root: string, directory = root): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    return entry.isDirectory()
      ? listFiles(root, path)
      : [relative(root, path).replaceAll("\\", "/")];
  });
}

describe("resolveStaticDemoArtifact", () => {
  const threadId = "7cfa5f8f-a2f8-47ad-acbd-da7137baf990";

  it("resolves a manifest-owned artifact", () => {
    expect(
      resolveStaticDemoArtifact(threadId, [
        "mnt",
        "user-data",
        "outputs",
        "index.html",
      ]),
    ).toBe(`/demo/threads/${threadId}/user-data/outputs/index.html`);
  });

  it.each([
    ["unknown", ["mnt", "user-data", "outputs", "index.html"]],
    [threadId, ["mnt", "user-data", "outputs", "missing.txt"]],
    [threadId, ["mnt", "user-data", "outputs", "..", "thread.json"]],
    [threadId, ["mnt", "user-data", "outputs", "%2e%2e", "thread.json"]],
    [threadId, ["mnt", "user-data", "outputs%2F..%2Fthread.json"]],
  ])("rejects an unknown or unsafe path", (candidateThreadId, segments) => {
    expect(resolveStaticDemoArtifact(candidateThreadId, segments)).toBeNull();
  });

  it("keeps the deterministic manifest in sync with the checked-in fixtures", () => {
    const threadsRoot = join(
      import.meta.dirname,
      "../../../../public/demo/threads",
    );
    const fixtureThreadIds = readdirSync(threadsRoot, { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .map((entry) => entry.name)
      .sort();

    expect([...DEMO_THREAD_IDS].sort()).toEqual(fixtureThreadIds);
    expect(Object.keys(STATIC_DEMO_ARTIFACTS).sort()).toEqual(fixtureThreadIds);

    for (const fixtureThreadId of fixtureThreadIds) {
      const fixtureFiles = listFiles(join(threadsRoot, fixtureThreadId))
        .filter((path) => path !== "thread.json")
        .sort();
      expect(
        [...(STATIC_DEMO_ARTIFACTS[fixtureThreadId] ?? [])].sort(),
      ).toEqual(fixtureFiles);
    }
  });
});

describe("public demo threads", () => {
  it("uses the host directory encoding for static files and preserves public IDs", () => {
    expect(demoDirectoryName("Notes")).toBe("~4e6f746573");
    expect(demoDirectoryName("notes")).toBe("notes");
    expect(pathOfPublicDemoThread("Notes")).toBe("/showcase/Notes");
  });

  it("recognizes only bundled demo thread IDs", () => {
    expect(isDemoThreadId(DEMO_THREAD_IDS[0])).toBe(true);
    expect(isDemoThreadId("not-a-demo-thread")).toBe(false);
  });

  it("builds an encoded public route in mock mode", () => {
    expect(pathOfPublicDemoThread("thread/id?")).toBe(
      "/showcase/thread%2Fid%3F",
    );
  });
});

it("exports and refreshes a Gateway history entry without an embedded thread ID", () => {
  const root = mkdtempSync(join(tmpdir(), "deerflow-demo-"));
  try {
    const home = join(root, "data");
    const outputs = join(home, "threads/~4e6f746573/user-data/outputs");
    mkdirSync(outputs, { recursive: true });
    writeFileSync(join(outputs, "result.txt"), "saved");
    writeFileSync(join(home, ".global-thread-directories-v1"), "");
    const transport = join(root, "history.mjs");
    writeFileSync(
      transport,
      'globalThis.fetch = async () => Response.json([{ checkpoint_id: "c1", values: { title: "Notes" } }]);',
    );
    const script = join(
      import.meta.dirname,
      "../../../../scripts/save-demo.js",
    );
    for (let run = 0; run < 2; run++) {
      execFileSync(
        process.execPath,
        [
          "--import",
          pathToFileURL(transport).href,
          script,
          "http://demo.local/threads/Notes",
        ],
        {
          cwd: root,
          env: { ...process.env, DEER_FLOW_HOME: home },
        },
      );
    }
    const exported = join(root, "public/demo/threads/~4e6f746573");
    expect(
      JSON.parse(readFileSync(join(exported, "thread.json"), "utf8")),
    ).toMatchObject({ thread_id: "Notes", checkpoint_id: "c1" });
    expect(
      readFileSync(join(exported, "user-data/outputs/result.txt"), "utf8"),
    ).toBe("saved");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
