import { config } from "dotenv";
import fs from "node:fs";
import path from "node:path";

import { demoDirectoryName } from "../src/core/threads/demo-directory.js";

async function attachmentsBucket(url, directory) {
  let home = process.env.DEER_FLOW_HOME;
  if (!home) {
    const launcher = path.resolve("../backend/.deer-flow");
    const standalone = path.resolve(
      process.env.DEER_FLOW_PROJECT_ROOT || "..",
      ".deer-flow",
    );
    const roots = [launcher, standalone].filter((root) =>
      fs.statSync(root, { throwIfNoEntry: false })?.isDirectory(),
    );
    const homes = [...new Set(roots.map((root) => fs.realpathSync(root)))];
    if (
      homes.length > 1 &&
      ["users", "threads"].some((name) =>
        fs.existsSync(path.join(standalone, name)),
      )
    ) {
      throw new Error(
        `Found both the local launcher home and a standalone thread store (${homes.join(", ")}). Set DEER_FLOW_HOME to the Gateway data root before exporting.`,
      );
    }
    home = homes[0] ?? launcher;
  }
  if (!fs.statSync(home, { throwIfNoEntry: false })?.isDirectory()) {
    throw new Error(
      `Cannot read the Gateway data root at ${home}. Check DEER_FLOW_HOME before exporting.`,
    );
  }
  // A legacy directory in either bucket may already contain two threads'
  // attachments, even when its spelling exactly matches the requested ID.
  if (
    !fs
      .statSync(path.join(home, ".thread-directory-layout-v4"), {
        throwIfNoEntry: false,
      })
      ?.isFile()
  ) {
    throw new Error(
      `No completed thread-directory upgrade in ${home}. Check DEER_FLOW_HOME and upgrade the Gateway data root before exporting.`,
    );
  }
  const identity = await fetch(new URL("/api/v1/auth/me", url));
  const legacy = path.join(home, "threads");
  if (identity.status !== 404) {
    if (!identity.ok)
      throw new Error(
        `Could not resolve the export owner (HTTP ${identity.status}).`,
      );
    const { id } = await identity.json();
    if (typeof id !== "string" || !/^[A-Za-z0-9_-]+$/.test(id))
      throw new Error("Invalid Gateway user ID.");
    const scoped = path.join(home, "users", id, "threads");
    if (
      fs.existsSync(path.join(scoped, directory, "user-data")) ||
      !fs.existsSync(path.join(legacy, directory, "user-data"))
    )
      return scoped;
  }
  return legacy;
}

export async function main() {
  const url = new URL(process.argv[2]);
  const threadId = decodeURIComponent(url.pathname.split("/").pop());
  if (
    !/^[A-Za-z0-9_-]{1,64}$/.test(threadId) ||
    /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i.test(threadId)
  ) {
    throw new Error("The URL must end with a valid thread ID.");
  }
  const directory = demoDirectoryName(threadId);
  const response = await fetch(
    new URL(`/api/langgraph/threads/${threadId}/history`, url),
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ limit: 10 }),
    },
  );
  if (!response.ok)
    throw new Error(`Could not load thread history (HTTP ${response.status}).`);
  const [data] = await response.json();
  if (!data) throw new Error("No thread history to export.");

  const bucket = await attachmentsBucket(url, directory);
  const source = path.join(bucket, directory);
  const names = fs.existsSync(bucket) ? fs.readdirSync(bucket) : [];
  if (
    !names.includes(directory) &&
    (names.includes(threadId) || fs.existsSync(source))
  ) {
    throw new Error(
      `The attachment directory at ${source} has a different spelling. Upgrade the source volume before exporting.`,
    );
  }
  const root = path.resolve("public/demo/threads");
  fs.mkdirSync(root, { recursive: true });
  const dest = path.join(root, directory);
  if (fs.existsSync(dest) && !fs.readdirSync(root).includes(directory)) {
    throw new Error(
      `An older demo uses a case variant of ${directory}. Move it aside before exporting.`,
    );
  }
  // An unavailable thread mount looks like a thread with no attachments.
  // Preserve a previous export until the source can be read again.
  if (
    fs.existsSync(path.join(dest, "user-data")) &&
    !fs
      .statSync(path.join(source, "user-data"), { throwIfNoEntry: false })
      ?.isDirectory()
  ) {
    throw new Error(
      `The source user-data directory for ${threadId} is unavailable. The existing demo was preserved.`,
    );
  }
  const stage = fs.mkdtempSync(path.join(root, ".export-"));
  const next = path.join(stage, "new");
  const previous = path.join(stage, "previous");
  try {
    fs.mkdirSync(next);
    fs.writeFileSync(
      path.join(next, "thread.json"),
      JSON.stringify(data, null, 2),
    );
    for (const area of ["outputs", "uploads"]) {
      const relative = path.join("user-data", area);
      const from = path.join(source, relative);
      if (fs.existsSync(from))
        fs.cpSync(from, path.join(next, relative), { recursive: true });
    }
    if (fs.existsSync(dest)) fs.renameSync(dest, previous);
    try {
      fs.renameSync(next, dest);
    } catch (error) {
      if (fs.existsSync(previous)) fs.renameSync(previous, dest);
      throw error;
    }
    fs.rmSync(previous, { recursive: true, force: true });
  } finally {
    if (!fs.existsSync(previous))
      fs.rmSync(stage, { recursive: true, force: true });
  }
  console.info(`Saved demo for thread ${threadId} to ${dest}`);
}

config();
await main();
